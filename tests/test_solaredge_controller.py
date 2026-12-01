"""Tests for SolarEdge active-power curtailment control."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import types
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"

_ps = types.ModuleType("power_sync")
_ps.__path__ = [str(ROOT)]
sys.modules.setdefault("power_sync", _ps)

_inverters = types.ModuleType("power_sync.inverters")
_inverters.__path__ = [str(ROOT / "inverters")]
sys.modules.setdefault("power_sync.inverters", _inverters)

from power_sync.inverters.solaredge import (
    SolarEdgeController,
    SolarEdgeEnergyController,
)


class _MemoryStore:
    def __init__(self):
        self.data = None
        self.history = []

    async def async_load(self):
        import copy

        return copy.deepcopy(self.data)

    async def async_save(self, data):
        import copy

        self.data = copy.deepcopy(data)
        self.history.append(self.data)


@pytest.fixture(autouse=True)
def control_journal(monkeypatch):
    stores = {}

    def create(controller, identity):
        return stores.setdefault((id(controller.hass), identity), _MemoryStore())

    monkeypatch.setattr(SolarEdgeEnergyController, "_create_store", create)
    return stores


def test_solaredge_load_following_maps_watts_to_percent():
    controller = SolarEdgeController(
        host="",
        rated_power_w=5000,
    )
    writes: list[int] = []

    async def fake_set(percent: int) -> bool:
        writes.append(percent)
        return True

    controller._set_active_power_limit = fake_set

    assert asyncio.run(controller.curtail(home_load_w=1251))
    assert writes == [26]


def test_solaredge_zero_curtail_and_restore_write_percent_limits():
    controller = SolarEdgeController(
        host="",
        rated_power_w=5000,
    )
    writes: list[int] = []

    async def fake_set(percent: int) -> bool:
        writes.append(percent)
        return True

    controller._set_active_power_limit = fake_set

    controller.read_active_power_limit = AsyncMock(return_value=100)
    assert asyncio.run(controller.curtail())
    assert asyncio.run(controller.restore())
    assert writes == [0, 100]
    controller.read_active_power_limit.assert_awaited_once()


@pytest.mark.parametrize("readback", [0, 50, None, "error"])
def test_solaredge_restore_ack_without_confirmed_limit_is_not_success(monkeypatch, readback):
    controller = SolarEdgeController(host="inverter")
    controller._set_active_power_limit = AsyncMock(return_value=True)
    reader = AsyncMock(side_effect=TimeoutError("unavailable")) if readback == "error" else AsyncMock(return_value=readback)
    controller.read_active_power_limit = reader
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)

    assert not asyncio.run(controller.restore())
    controller._set_active_power_limit.assert_awaited_once_with(100)
    assert reader.await_count == 3
    assert sleep.await_count == 2


def test_solaredge_restore_allows_delayed_limit_then_confirms(monkeypatch):
    controller = SolarEdgeController(host="inverter")
    controller._set_active_power_limit = AsyncMock(return_value=True)
    controller.read_active_power_limit = AsyncMock(side_effect=[0, None, 100])
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    assert asyncio.run(controller.restore())
    controller._set_active_power_limit.assert_awaited_once_with(100)
    assert controller.read_active_power_limit.await_count == 3


def test_solaredge_restore_rejected_write_does_not_read_or_retry():
    controller = SolarEdgeController(host="inverter")
    controller._set_active_power_limit = AsyncMock(return_value=False)
    controller.read_active_power_limit = AsyncMock(return_value=100)
    assert not asyncio.run(controller.restore())
    controller._set_active_power_limit.assert_awaited_once_with(100)
    controller.read_active_power_limit.assert_not_awaited()


@pytest.mark.parametrize("fresh", [True, False])
def test_solaredge_restore_entity_cache_requires_fresh_confirmation(monkeypatch, fresh):
    state = types.SimpleNamespace(state="100", last_reported=datetime.now(timezone.utc) - timedelta(minutes=10))
    async def service(domain, name, data, *, blocking):
        if domain == "homeassistant" and fresh:
            state.last_reported = datetime.now(timezone.utc)
    hass = types.SimpleNamespace(states=types.SimpleNamespace(get=lambda _: state), services=types.SimpleNamespace(async_call=service))
    controller = SolarEdgeController(host="", hass=hass)
    controller._connected = True
    controller._use_entity_mode = True
    controller._active_power_limit_entity = "number.solaredge_active_power_limit"
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    assert asyncio.run(controller.restore()) is fresh


@pytest.mark.parametrize("raw, expected", [(0, 0), (100, 100), (1, 1), (65535, None), (-1, None), (None, None)])
def test_solaredge_active_limit_readback_validates_direct_register(raw, expected):
    controller = SolarEdgeController(host="inverter")
    controller._connected = True
    controller._read_holding_registers = AsyncMock(return_value=None if raw is None else [raw])
    controller._set_active_power_limit = AsyncMock()
    assert asyncio.run(controller.read_active_power_limit()) == expected
    controller._read_holding_registers.assert_awaited_once_with(controller.REG_ACTIVE_POWER_LIMIT, 1)
    controller._set_active_power_limit.assert_not_awaited()


@pytest.mark.parametrize("fresh", [True, False])
@pytest.mark.parametrize("raw, expected", [("0", 0), ("0.5", 0.5), ("100", 100), ("nan", None), ("inf", None), ("unavailable", None)])
def test_solaredge_active_limit_entity_requires_fresh_selected_readback(fresh, raw, expected):
    selected = "number.custom_active_power_limit"
    state = types.SimpleNamespace(state="0", last_reported=datetime.now(timezone.utc) - timedelta(minutes=10))
    other = types.SimpleNamespace(state="0", last_reported=datetime.now(timezone.utc))
    states = {selected: state, "number.solaredge_active_power_limit": other}
    async def refresh(domain, service, data, *, blocking):
        assert (domain, service, data, blocking) == ("homeassistant", "update_entity", {"entity_id": selected}, True)
        state.state = raw
        if fresh:
            state.last_reported = datetime.now(timezone.utc)
    hass = types.SimpleNamespace(states=types.SimpleNamespace(get=states.get),
                                 services=types.SimpleNamespace(async_call=refresh))
    controller = SolarEdgeController(host="", entity_prefix="custom", hass=hass)
    controller._connected = True
    controller._use_entity_mode = True
    controller._active_power_limit_entity = selected
    assert asyncio.run(controller.read_active_power_limit()) == (expected if fresh else None)


@pytest.mark.parametrize("blocked", ["none", "busy", "health", "permission"])
def test_solaredge_read_only_control_uses_shared_lock_without_mutation(blocked):
    async def scenario():
        controller = SolarEdgeEnergyController(_SEHass(), entity_prefix="solaredge")
        session = controller._coordinator()
        await controller._load_session(session)
        if blocked == "health":
            session.health = "reconciliation_required"
        if blocked == "busy":
            await session.lock.acquire()
        saved = session.store.data.copy() if session.store.data else None
        async def read():
            assert session.lock.locked()
            return 100
        callback = AsyncMock(side_effect=read)
        try:
            result = await controller.read_external_control(callback, read_allowed=lambda: blocked != "permission")
            assert result == (100 if blocked == "none" else None)
            assert callback.await_count == (1 if blocked == "none" else 0)
            assert session.store.data == saved
        finally:
            if blocked == "busy":
                session.lock.release()
    asyncio.run(scenario())


@pytest.mark.parametrize("entity_prefix", ["custom", "custom_*"])
def test_solaredge_entity_fallback_prefers_configured_prefix(entity_prefix: str):
    class State:
        def __init__(self, state: str) -> None:
            self.state = state

    class States:
        def __init__(self) -> None:
            self._states = {
                "number.custom_active_power_limit": State("100"),
                "number.solaredge_active_power_limit": State("100"),
            }

        def get(self, entity_id: str):
            return self._states.get(entity_id)

    class Services:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, dict]] = []

        async def async_call(self, domain: str, service: str, data: dict, blocking: bool = False):
            self.calls.append((domain, service, data))

    class Hass:
        def __init__(self) -> None:
            self.states = States()
            self.services = Services()

    hass = Hass()
    controller = SolarEdgeController(
        host="",
        entity_prefix=entity_prefix,
        hass=hass,
    )

    assert asyncio.run(controller.connect())
    assert asyncio.run(controller.curtail(home_load_w=1000))
    assert hass.services.calls == [
        (
            "number",
            "set_value",
            {"entity_id": "number.custom_active_power_limit", "value": 20},
        )
    ]


def test_solaredge_energy_bridge_maps_modbus_multi_battery_entities():
    class State:
        def __init__(self, entity_id: str, state: str, attributes: dict | None = None) -> None:
            self.entity_id = entity_id
            self.state = state
            self.attributes = attributes or {}

    class States:
        def __init__(self) -> None:
            self._states = {
                "sensor.solaredge_i1_b1_state_of_energy": State(
                    "sensor.solaredge_i1_b1_state_of_energy",
                    "64",
                    {"unit_of_measurement": "%"},
                ),
                "sensor.solaredge_i1_b1_dc_power": State(
                    "sensor.solaredge_i1_b1_dc_power",
                    "-1800",
                    {"unit_of_measurement": "W"},
                ),
                "sensor.solaredge_i1_dc_power": State(
                    "sensor.solaredge_i1_dc_power",
                    "3200",
                    {"unit_of_measurement": "W"},
                ),
                "sensor.solaredge_m1_ac_power": State(
                    "sensor.solaredge_m1_ac_power",
                    "-500",
                    {"unit_of_measurement": "W"},
                ),
                "sensor.solaredge_i1_ac_power": State(
                    "sensor.solaredge_i1_ac_power",
                    "3200",
                    {"unit_of_measurement": "W"},
                ),
            }

        def get(self, entity_id: str | None):
            return self._states.get(entity_id or "")

        def async_all(self, domain: str | None = None):
            if domain is None:
                return list(self._states.values())
            prefix = f"{domain}."
            return [
                state
                for state in self._states.values()
                if state.entity_id.startswith(prefix)
            ]

    class Hass:
        def __init__(self) -> None:
            self.states = States()

    controller = SolarEdgeEnergyController(Hass(), entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    status = controller.get_status()

    assert controller._entity_map["battery_level"] == (
        "sensor.solaredge_i1_b1_state_of_energy"
    )
    assert status["battery_level"] == 64.0
    assert status["battery_power"] == 1.8
    assert status["grid_power"] == 0.5
    assert status["solar_power"] == pytest.approx(1.4)
    assert status["load_power"] == pytest.approx(3.7)


def test_solaredge_energy_bridge_uses_import_export_fallbacks():
    class State:
        def __init__(self, entity_id: str, state: str, attributes: dict | None = None) -> None:
            self.entity_id = entity_id
            self.state = state
            self.attributes = attributes or {}

    class States:
        def __init__(self) -> None:
            self._states = {
                "sensor.solaredge_b1_state_of_energy": State(
                    "sensor.solaredge_b1_state_of_energy",
                    "41",
                    {"unit_of_measurement": "%"},
                ),
                "sensor.solaredge_b1_battery_charge_power": State(
                    "sensor.solaredge_b1_battery_charge_power",
                    "700",
                    {"unit_of_measurement": "W"},
                ),
                "sensor.solaredge_b1_battery_discharge_power": State(
                    "sensor.solaredge_b1_battery_discharge_power",
                    "200",
                    {"unit_of_measurement": "W"},
                ),
                "sensor.solaredge_grid_import_power": State(
                    "sensor.solaredge_grid_import_power",
                    "1.4",
                    {"unit_of_measurement": "kW"},
                ),
                "sensor.solaredge_grid_export_power": State(
                    "sensor.solaredge_grid_export_power",
                    "0.3",
                    {"unit_of_measurement": "kW"},
                ),
                "sensor.solaredge_pv_power": State(
                    "sensor.solaredge_pv_power",
                    "2.1",
                    {"unit_of_measurement": "kW"},
                ),
            }

        def get(self, entity_id: str | None):
            return self._states.get(entity_id or "")

        def async_all(self, domain: str | None = None):
            if domain is None:
                return list(self._states.values())
            prefix = f"{domain}."
            return [
                state
                for state in self._states.values()
                if state.entity_id.startswith(prefix)
            ]

    class Hass:
        def __init__(self) -> None:
            self.states = States()

    controller = SolarEdgeEnergyController(Hass(), entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    status = controller.get_status()

    assert status["battery_power"] == pytest.approx(-0.5)
    assert status["grid_power"] == pytest.approx(1.1)
    assert status["load_power"] == pytest.approx(2.7)


class _SEState:
    def __init__(self, entity_id: str, state: str, attributes: dict | None = None) -> None:
        self.entity_id = entity_id
        self.state = state
        self.attributes = attributes or {}
        self.last_reported = datetime.now(timezone.utc)
        self.last_updated = self.last_reported


class _SEStates:
    def __init__(self, states: dict[str, _SEState]) -> None:
        self._states = states

    def get(self, entity_id: str | None):
        return self._states.get(entity_id or "")

    def async_all(self, domain: str | None = None):
        if domain is None:
            return list(self._states.values())
        prefix = f"{domain}."
        return [
            state
            for state in self._states.values()
            if state.entity_id.startswith(prefix)
        ]


@pytest.mark.parametrize("meter_w", [-437.6, 422.6])
@pytest.mark.parametrize("helper_state", ["stale_zero", "unavailable", "fresh_conflict"])
def test_solaredge_native_meter_precedes_optional_split_helpers(meter_w, helper_state):
    """An unchanged generic export helper must not blank fresh native flows."""
    hass = _SEHass(include_control=False)
    now = datetime.now(timezone.utc)
    meter = _SEState("sensor.solaredge_i1_m1_ac_power", str(meter_w), {"unit_of_measurement": "W"})
    imported = _SEState("sensor.inverter_import_power", "437.6", {"unit_of_measurement": "W"})
    exported = _SEState("sensor.inverter_export_power", "0", {"unit_of_measurement": "W"})
    if helper_state == "stale_zero":
        exported.last_reported = now - timedelta(minutes=14)
    elif helper_state == "unavailable":
        exported.state = "unavailable"
    else:
        exported.state = "1000"
    hass.states._states.update({s.entity_id: s for s in (meter, imported, exported)})
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    assert asyncio.run(controller.connect())

    status = controller.get_status()
    assert status["telemetry_ready"] is True
    assert status["grid_power"] == pytest.approx(-meter_w / 1000)
    assert meter.entity_id in controller._telemetry_entity_ids()
    assert imported.entity_id not in controller._telemetry_entity_ids()
    assert exported.entity_id not in controller._telemetry_entity_ids()

    # Native freshness still fails closed even if optional helpers are fresh.
    imported.last_reported = exported.last_reported = datetime.now(timezone.utc)
    meter.last_reported = now - timedelta(seconds=121)
    assert controller.get_status()["telemetry_ready"] is False
    meter.last_reported = datetime.now(timezone.utc)
    assert controller.get_status()["telemetry_ready"] is True
    assert hass.services.calls == []


@pytest.mark.parametrize("export_state,ready", [("0", True), ("unavailable", False)])
def test_solaredge_split_helpers_remain_guarded_fallback(export_state, ready):
    hass = _SEHass(include_control=False)
    meter = _SEState("sensor.solaredge_i1_m1_ac_power", "unavailable")
    imported = _SEState("sensor.inverter_import_power", "437.6", {"unit_of_measurement": "W"})
    exported = _SEState("sensor.inverter_export_power", export_state, {"unit_of_measurement": "W"})
    hass.states._states.update({s.entity_id: s for s in (meter, imported, exported)})
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    assert asyncio.run(controller.connect())
    assert controller.get_status()["telemetry_ready"] is ready
    assert controller.get_status()["grid_power"] == pytest.approx(0.4376)
    assert meter.entity_id not in controller._telemetry_entity_ids()
    exported.last_reported = datetime.now(timezone.utc) - timedelta(seconds=121)
    assert controller.get_status()["telemetry_ready"] is False
    assert hass.services.calls == []


def test_solaredge_energy_bridge_does_not_map_battery_dc_power_as_solar():
    class Hass:
        def __init__(self) -> None:
            self.states = _SEStates(
                {
                    "sensor.solaredge_b1_state_of_energy": _SEState(
                        "sensor.solaredge_b1_state_of_energy",
                        "8",
                        {"unit_of_measurement": "%"},
                    ),
                    "sensor.solaredge_b1_dc_power": _SEState(
                        "sensor.solaredge_b1_dc_power",
                        "-1800",
                        {"unit_of_measurement": "W"},
                    ),
                    "sensor.solaredge_m1_ac_power": _SEState(
                        "sensor.solaredge_m1_ac_power",
                        "-1800",
                        {"unit_of_measurement": "W"},
                    ),
                    "sensor.solaredge_load_power": _SEState(
                        "sensor.solaredge_load_power",
                        "1800",
                        {"unit_of_measurement": "W"},
                    ),
                }
            )

    controller = SolarEdgeEnergyController(Hass(), entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    status = controller.get_status()

    assert controller._entity_map["battery_power"] == "sensor.solaredge_b1_dc_power"
    assert "solar_power" not in controller._entity_map
    assert status["battery_power"] == pytest.approx(1.8)
    assert status["solar_power"] == 0.0
    assert status["load_power"] == pytest.approx(1.8)


@pytest.mark.parametrize(
    ("inverter_dc", "battery_dc", "expected_solar"),
    [
        (1.25, -1.25, 0.0),  # nighttime battery discharge
        (4.0, 1.0, 5.0),  # daylight battery charging
        (4.0, -1.0, 3.0),  # daylight battery discharging
    ],
)
def test_solaredge_energy_bridge_reconstructs_pv_from_dc_and_battery(
    inverter_dc: float,
    battery_dc: float,
    expected_solar: float,
):
    class Hass:
        def __init__(self) -> None:
            self.states = _SEStates(
                {
                    "sensor.solaredge_b1_state_of_energy": _SEState(
                        "sensor.solaredge_b1_state_of_energy", "55", {"unit_of_measurement": "%"}
                    ),
                    "sensor.solaredge_i1_ac_power": _SEState(
                        "sensor.solaredge_i1_ac_power", "1.2", {"unit_of_measurement": "kW"}
                    ),
                    "sensor.solaredge_i1_dc_power": _SEState(
                        "sensor.solaredge_i1_dc_power", str(inverter_dc), {"unit_of_measurement": "kW"}
                    ),
                    "sensor.solaredge_i1_b1_dc_power": _SEState(
                        "sensor.solaredge_i1_b1_dc_power", str(battery_dc), {"unit_of_measurement": "kW"}
                    ),
                }
            )

    controller = SolarEdgeEnergyController(Hass(), entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    status = controller.get_status()

    assert status["solar_power"] == pytest.approx(expected_solar)


def test_solaredge_energy_bridge_prefers_pv_strings_and_sums_battery_channels():
    class Hass:
        def __init__(self) -> None:
            self.states = _SEStates(
                {
                    "sensor.solaredge_b1_state_of_energy": _SEState(
                        "sensor.solaredge_b1_state_of_energy", "55", {"unit_of_measurement": "%"}
                    ),
                    "sensor.solaredge_i1_ac_power": _SEState(
                        "sensor.solaredge_i1_ac_power", "9.0", {"unit_of_measurement": "kW"}
                    ),
                    "sensor.solaredge_i1_dc_power": _SEState(
                        "sensor.solaredge_i1_dc_power", "8.0", {"unit_of_measurement": "kW"}
                    ),
                    "sensor.solaredge_i1_b1_dc_power": _SEState(
                        "sensor.solaredge_i1_b1_dc_power", "-1.0", {"unit_of_measurement": "kW"}
                    ),
                    "sensor.solaredge_i1_b2_dc_power": _SEState(
                        "sensor.solaredge_i1_b2_dc_power", "-0.5", {"unit_of_measurement": "kW"}
                    ),
                    "sensor.solaredge_i1_pv1_power": _SEState(
                        "sensor.solaredge_i1_pv1_power", "0.6", {"unit_of_measurement": "kW"}
                    ),
                    "sensor.solaredge_i1_pv2_power": _SEState(
                        "sensor.solaredge_i1_pv2_power", "0.4", {"unit_of_measurement": "kW"}
                    ),
                }
            )

    controller = SolarEdgeEnergyController(Hass(), entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    status = controller.get_status()

    assert status["solar_power"] == pytest.approx(1.0)
    assert status["battery_power"] == pytest.approx(1.5)


def test_solaredge_energy_bridge_rejects_pv_strings_with_incomplete_battery_channels():
    class Hass:
        def __init__(self) -> None:
            self.states = _SEStates(
                {
                    "sensor.solaredge_b1_state_of_energy": _SEState(
                        "sensor.solaredge_b1_state_of_energy", "55", {"unit_of_measurement": "%"}
                    ),
                    "sensor.solaredge_i1_dc_power": _SEState(
                        "sensor.solaredge_i1_dc_power", "2.0", {"unit_of_measurement": "kW"}
                    ),
                    "sensor.solaredge_i1_b1_dc_power": _SEState(
                        "sensor.solaredge_i1_b1_dc_power", "-0.5", {"unit_of_measurement": "kW"}
                    ),
                    "sensor.solaredge_i1_b2_dc_power": _SEState(
                        "sensor.solaredge_i1_b2_dc_power", "unavailable", {"unit_of_measurement": "kW"}
                    ),
                    "sensor.solaredge_i1_pv1_power": _SEState(
                        "sensor.solaredge_i1_pv1_power", "1.0", {"unit_of_measurement": "kW"}
                    ),
                    "sensor.solaredge_i1_pv2_power": _SEState(
                        "sensor.solaredge_i1_pv2_power", "0.5", {"unit_of_measurement": "kW"}
                    ),
                }
            )

    controller = SolarEdgeEnergyController(Hass(), entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    status = controller.get_status()

    assert status["solar_power"] == 0.0
    assert status["telemetry_ready"] is False


def test_solaredge_energy_bridge_uses_complete_pv_strings_without_inverter_dc():
    class Hass:
        def __init__(self) -> None:
            self.states = _SEStates(
                {
                    "sensor.solaredge_b1_state_of_energy": _SEState(
                        "sensor.solaredge_b1_state_of_energy", "55", {"unit_of_measurement": "%"}
                    ),
                    "sensor.solaredge_i1_dc_power": _SEState(
                        "sensor.solaredge_i1_dc_power", "unknown", {"unit_of_measurement": "kW"}
                    ),
                    "sensor.solaredge_i1_b1_dc_power": _SEState(
                        "sensor.solaredge_i1_b1_dc_power", "-0.5", {"unit_of_measurement": "kW"}
                    ),
                    "sensor.solaredge_i1_pv1_power": _SEState(
                        "sensor.solaredge_i1_pv1_power", "1.0", {"unit_of_measurement": "kW"}
                    ),
                    "sensor.solaredge_i1_pv2_power": _SEState(
                        "sensor.solaredge_i1_pv2_power", "0.5", {"unit_of_measurement": "kW"}
                    ),
                }
            )

    controller = SolarEdgeEnergyController(Hass(), entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    status = controller.get_status()

    assert status["solar_power"] == pytest.approx(1.5)
    assert status["telemetry_ready"] is True


@pytest.mark.parametrize("invalid_value", ["nan", "inf", "-inf"])
def test_solaredge_energy_bridge_rejects_non_finite_power(invalid_value: str):
    class Hass:
        def __init__(self) -> None:
            self.states = _SEStates(
                {
                    "sensor.solaredge_b1_state_of_energy": _SEState(
                        "sensor.solaredge_b1_state_of_energy", "55", {"unit_of_measurement": "%"}
                    ),
                    "sensor.solaredge_i1_dc_power": _SEState(
                        "sensor.solaredge_i1_dc_power", "2.0", {"unit_of_measurement": "kW"}
                    ),
                    "sensor.solaredge_i1_b1_dc_power": _SEState(
                        "sensor.solaredge_i1_b1_dc_power", invalid_value, {"unit_of_measurement": "kW"}
                    ),
                }
            )

    controller = SolarEdgeEnergyController(Hass(), entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    status = controller.get_status()

    assert status["battery_power"] == 0.0
    assert status["solar_power"] == 0.0
    assert status["telemetry_ready"] is False


@pytest.mark.parametrize(
    ("inverter_dc", "battery_dc"),
    [(None, -1.0), (2.0, None)],
)
def test_solaredge_energy_bridge_fails_closed_when_dc_is_unavailable(
    inverter_dc: float | None,
    battery_dc: float | None,
):
    def state(entity_id: str, value: float | None) -> _SEState:
        return _SEState(
            entity_id,
            "unavailable" if value is None else str(value),
            {"unit_of_measurement": "kW"},
        )

    states = {
        "sensor.solaredge_b1_state_of_energy": _SEState(
            "sensor.solaredge_b1_state_of_energy", "55", {"unit_of_measurement": "%"}
        ),
        "sensor.solaredge_i1_ac_power": state("sensor.solaredge_i1_ac_power", 2.2),
        "sensor.solaredge_i1_dc_power": state("sensor.solaredge_i1_dc_power", inverter_dc),
        "sensor.solaredge_i1_b1_dc_power": state(
            "sensor.solaredge_i1_b1_dc_power", battery_dc
        ),
    }

    class Hass:
        def __init__(self) -> None:
            self.states = _SEStates(states)

    controller = SolarEdgeEnergyController(Hass(), entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    status = controller.get_status()
    assert status["solar_power"] == 0.0
    assert status["telemetry_ready"] is False


def test_solaredge_energy_bridge_preserves_ac_priority_without_battery_source():
    class Hass:
        def __init__(self) -> None:
            self.states = _SEStates(
                {
                    "sensor.solaredge_b1_state_of_energy": _SEState(
                        "sensor.solaredge_b1_state_of_energy", "55", {"unit_of_measurement": "%"}
                    ),
                    "sensor.solaredge_i1_ac_power": _SEState(
                        "sensor.solaredge_i1_ac_power", "1.2", {"unit_of_measurement": "kW"}
                    ),
                    "sensor.solaredge_i1_dc_power": _SEState(
                        "sensor.solaredge_i1_dc_power", "2.5", {"unit_of_measurement": "kW"}
                    ),
                }
            )

    controller = SolarEdgeEnergyController(Hass(), entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    assert controller.get_status()["solar_power"] == pytest.approx(1.2)


def test_solaredge_energy_bridge_maps_generic_dc_as_inverter_without_battery():
    class Hass:
        def __init__(self) -> None:
            self.states = _SEStates(
                {
                    "sensor.solaredge_b1_state_of_energy": _SEState(
                        "sensor.solaredge_b1_state_of_energy", "55", {"unit_of_measurement": "%"}
                    ),
                    "sensor.solaredge_dc_power": _SEState(
                        "sensor.solaredge_dc_power", "2.5", {"unit_of_measurement": "kW"}
                    ),
                }
            )

    controller = SolarEdgeEnergyController(Hass(), entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    status = controller.get_status()

    assert controller._entity_map["inverter_dc_power"] == "sensor.solaredge_dc_power"
    assert "battery_power" not in controller._entity_map
    assert status["solar_power"] == pytest.approx(2.5)
    assert status["telemetry_ready"] is True


def test_solaredge_energy_bridge_rejects_unavailable_discovered_battery_channel():
    class Hass:
        def __init__(self) -> None:
            self.states = _SEStates(
                {
                    "sensor.solaredge_b1_state_of_energy": _SEState(
                        "sensor.solaredge_b1_state_of_energy", "55", {"unit_of_measurement": "%"}
                    ),
                    "sensor.solaredge_i1_ac_power": _SEState(
                        "sensor.solaredge_i1_ac_power", "2.2", {"unit_of_measurement": "kW"}
                    ),
                    "sensor.solaredge_i1_dc_power": _SEState(
                        "sensor.solaredge_i1_dc_power", "2.0", {"unit_of_measurement": "kW"}
                    ),
                    "sensor.solaredge_i1_b1_dc_power": _SEState(
                        "sensor.solaredge_i1_b1_dc_power", "unavailable", {"unit_of_measurement": "kW"}
                    ),
                    "sensor.solaredge_i1_b2_dc_power": _SEState(
                        "sensor.solaredge_i1_b2_dc_power", "-0.5", {"unit_of_measurement": "kW"}
                    ),
                }
            )

    controller = SolarEdgeEnergyController(Hass(), entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    status = controller.get_status()

    assert status["battery_power"] == 0.0
    assert status["solar_power"] == 0.0
    assert status["telemetry_ready"] is False


def test_solaredge_energy_bridge_allows_ac_fallback_without_battery_source():
    class Hass:
        def __init__(self) -> None:
            self.states = _SEStates(
                {
                    "sensor.solaredge_b1_state_of_energy": _SEState(
                        "sensor.solaredge_b1_state_of_energy", "55", {"unit_of_measurement": "%"}
                    ),
                    "sensor.solaredge_i1_ac_power": _SEState(
                        "sensor.solaredge_i1_ac_power", "2.2", {"unit_of_measurement": "kW"}
                    ),
                }
            )

    controller = SolarEdgeEnergyController(Hass(), entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    status = controller.get_status()

    assert status["solar_power"] == pytest.approx(2.2)
    assert status["telemetry_ready"] is True


def test_solaredge_ac_daily_energy_is_not_a_pv_total_when_battery_is_present():
    class Hass:
        def __init__(self) -> None:
            self.states = _SEStates(
                {
                    "sensor.solaredge_b1_state_of_energy": _SEState(
                        "sensor.solaredge_b1_state_of_energy", "55", {"unit_of_measurement": "%"}
                    ),
                    "sensor.solaredge_b1_dc_power": _SEState(
                        "sensor.solaredge_b1_dc_power", "-1.25", {"unit_of_measurement": "kW"}
                    ),
                    "sensor.solaredge_i1_ac_energy_today": _SEState(
                        "sensor.solaredge_i1_ac_energy_today", "12.5", {"unit_of_measurement": "kWh"}
                    ),
                }
            )

    controller = SolarEdgeEnergyController(Hass(), entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    assert controller.get_status()["daily_solar_energy_kwh"] is None


def test_solaredge_explicit_solar_daily_energy_is_preserved_with_battery():
    class Hass:
        def __init__(self) -> None:
            self.states = _SEStates(
                {
                    "sensor.solaredge_b1_state_of_energy": _SEState(
                        "sensor.solaredge_b1_state_of_energy", "55", {"unit_of_measurement": "%"}
                    ),
                    "sensor.solaredge_b1_dc_power": _SEState(
                        "sensor.solaredge_b1_dc_power", "-1.25", {"unit_of_measurement": "kW"}
                    ),
                    "sensor.solaredge_i1_ac_energy_today": _SEState(
                        "sensor.solaredge_i1_ac_energy_today", "12.5", {"unit_of_measurement": "kWh"}
                    ),
                    "sensor.solaredge_solar_energy_today": _SEState(
                        "sensor.solaredge_solar_energy_today", "7.5", {"unit_of_measurement": "kWh"}
                    ),
                }
            )

    controller = SolarEdgeEnergyController(Hass(), entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    assert controller.get_status()["daily_solar_energy_kwh"] == pytest.approx(7.5)


def test_solaredge_energy_bridge_prefers_battery1_power_over_inverter_dc_power():
    class Hass:
        def __init__(self) -> None:
            self.states = _SEStates(
                {
                    "sensor.solaredge_battery1_state_of_energy": _SEState(
                        "sensor.solaredge_battery1_state_of_energy",
                        "81",
                        {"unit_of_measurement": "%"},
                    ),
                    "sensor.solaredge_dc_power": _SEState(
                        "sensor.solaredge_dc_power",
                        "1898.5",
                        {"unit_of_measurement": "W"},
                    ),
                    "sensor.solaredge_battery1_power": _SEState(
                        "sensor.solaredge_battery1_power",
                        "-4419",
                        {"unit_of_measurement": "W"},
                    ),
                    "sensor.solaredge_ac_power": _SEState(
                        "sensor.solaredge_ac_power",
                        "1930.8",
                        {"unit_of_measurement": "W"},
                    ),
                    "sensor.solaredge_m1_ac_power": _SEState(
                        "sensor.solaredge_m1_ac_power",
                        "0",
                        {"unit_of_measurement": "W"},
                    ),
                }
            )

    controller = SolarEdgeEnergyController(Hass(), entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    status = controller.get_status()

    assert controller._entity_map["battery_power"] == "sensor.solaredge_battery1_power"
    assert status["battery_power"] == pytest.approx(4.419)
    assert status["solar_power"] == 0.0
    assert status["load_power"] == pytest.approx(4.419)


def test_solaredge_m1_kwh_counters_are_reported_as_lifetime_totals():
    class Hass:
        def __init__(self) -> None:
            self.states = _SEStates(
                {
                    "sensor.solaredge_b1_state_of_energy": _SEState(
                        "sensor.solaredge_b1_state_of_energy",
                        "65",
                        {"unit_of_measurement": "%"},
                    ),
                    "sensor.solaredge_m1_imported_kwh": _SEState(
                        "sensor.solaredge_m1_imported_kwh",
                        "12345.6",
                        {"unit_of_measurement": "kWh"},
                    ),
                    "sensor.solaredge_m1_exported_kwh": _SEState(
                        "sensor.solaredge_m1_exported_kwh",
                        "6543.2",
                        {"unit_of_measurement": "kWh"},
                    ),
                }
            )

    controller = SolarEdgeEnergyController(Hass(), entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    status = controller.get_status()

    assert status["daily_grid_import_kwh"] is None
    assert status["daily_grid_export_kwh"] is None
    assert status["total_grid_import_kwh"] == pytest.approx(12345.6)
    assert status["total_grid_export_kwh"] == pytest.approx(6543.2)


def test_solaredge_energy_bridge_maps_ev_charger_power():
    class Hass:
        def __init__(self) -> None:
            self.states = _SEStates(
                {
                    "sensor.solaredge_b1_state_of_energy": _SEState(
                        "sensor.solaredge_b1_state_of_energy",
                        "65",
                        {"unit_of_measurement": "%"},
                    ),
                    "sensor.ev_charger_power": _SEState(
                        "sensor.ev_charger_power",
                        "7.4",
                        {
                            "unit_of_measurement": "kW",
                            "friendly_name": "SolarEdge EV Charger EV Charger Power",
                        },
                    ),
                }
            )

    controller = SolarEdgeEnergyController(Hass(), entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    status = controller.get_status()

    assert controller._entity_map["ev_power"] == "sensor.ev_charger_power"
    assert status["ev_power"] == pytest.approx(7.4)


class _SEServices:
    def __init__(self, states: _SEStates) -> None:
        self._states = states
        self.calls: list[tuple[str, str, dict]] = []

    async def async_call(self, domain: str, service: str, data: dict, blocking: bool = False):
        self.calls.append((domain, service, data))
        entity_id = data.get("entity_id")
        state = self._states.get(entity_id)
        if not state:
            return
        if domain == "number" and service == "set_value":
            state.state = str(data["value"])
        elif domain == "select" and service == "select_option":
            state.state = str(data["option"])
        elif domain == "switch" and service in {"turn_on", "turn_off"}:
            state.state = "on" if service == "turn_on" else "off"


class _SEFailingServices(_SEServices):
    def __init__(
        self,
        states: _SEStates,
        failing_entity_id: str,
        reflect_delay: float | None = None,
    ) -> None:
        super().__init__(states)
        self._failing_entity_id = failing_entity_id
        self._reflect_delay = reflect_delay

    async def async_call(
        self,
        domain: str,
        service: str,
        data: dict,
        blocking: bool = False,
    ):
        if data.get("entity_id") != self._failing_entity_id:
            return await super().async_call(domain, service, data, blocking)
        self.calls.append((domain, service, data))
        if self._reflect_delay is not None:
            async def reflect_state():
                await asyncio.sleep(self._reflect_delay)
                state = self._states.get(self._failing_entity_id)
                if state and domain == "select":
                    state.state = str(data["option"])
                elif state and domain == "number":
                    state.state = str(data["value"])

            asyncio.create_task(reflect_state())
        raise TimeoutError("service call timed out")


class _SEHass:
    def __init__(self, include_control: bool = True) -> None:
        states = {
            "sensor.solaredge_b1_state_of_energy": _SEState(
                "sensor.solaredge_b1_state_of_energy",
                "55",
                {"unit_of_measurement": "%"},
            ),
            "sensor.solaredge_b1_dc_power": _SEState(
                "sensor.solaredge_b1_dc_power",
                "0",
                {"unit_of_measurement": "W"},
            ),
            "sensor.solaredge_i1_dc_power": _SEState(
                "sensor.solaredge_i1_dc_power",
                "0",
                {"unit_of_measurement": "W"},
            ),
        }
        if include_control:
            states.update(
                {
                    "select.solaredge_storage_control_mode": _SEState(
                        "select.solaredge_storage_control_mode",
                        "Maximize Self Consumption",
                        {"options": ["Maximize Self Consumption", "Remote Control"]},
                    ),
                    "select.solaredge_storage_command_mode": _SEState(
                        "select.solaredge_storage_command_mode",
                        "Stop",
                        {"options": ["Stop", "Charge", "Discharge"]},
                    ),
                    "number.solaredge_storage_charge_limit": _SEState(
                        "number.solaredge_storage_charge_limit",
                        "0",
                        {"unit_of_measurement": "W", "max": 6000},
                    ),
                    "number.solaredge_storage_discharge_limit": _SEState(
                        "number.solaredge_storage_discharge_limit",
                        "0",
                        {"unit_of_measurement": "W", "max": 6000},
                    ),
                    "number.solaredge_storage_command_timeout": _SEState(
                        "number.solaredge_storage_command_timeout",
                        "0",
                        {"unit_of_measurement": "s"},
                    ),
                    "number.solaredge_backup_reserve": _SEState(
                        "number.solaredge_backup_reserve",
                        "15",
                        {"unit_of_measurement": "%"},
                    ),
                    "switch.solaredge_allow_grid_charge": _SEState(
                        "switch.solaredge_allow_grid_charge",
                        "off",
                    ),
                }
            )
        self.states = _SEStates(states)
        self.services = _SEServices(self.states)


def test_solaredge_energy_bridge_discovers_control_entities():
    hass = _SEHass()
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    assert controller.control_available()
    assert controller.missing_control_entities() == []
    assert controller._control_entity_map["storage_control_mode"] == (
        "select.solaredge_storage_control_mode"
    )
    assert controller._control_entity_map["backup_reserve"] == (
        "number.solaredge_backup_reserve"
    )
    assert controller.get_status()["telemetry_ready"] is True


def test_solaredge_control_discovery_prefers_valid_storage_entities():
    hass = _SEHass()
    hass.states._states.update(
        {
            "select.solaredge_i1_storage_control_mode": _SEState(
                "select.solaredge_i1_storage_control_mode",
                "Maximize Self Consumption",
                {"options": ["Maximize Self Consumption", "Remote Control"]},
            ),
            "select.solaredge_i1_limit_control_mode": _SEState(
                "select.solaredge_i1_limit_control_mode",
                "Export Control",
                {"options": ["Export Control", "Production Control"]},
            ),
            "number.solaredge_i1_storage_charge_limit": _SEState(
                "number.solaredge_i1_storage_charge_limit",
                "11400",
                {"unit_of_measurement": "W", "min": 0, "max": 11400},
            ),
            "number.solaredge_i1_ac_charge_limit": _SEState(
                "number.solaredge_i1_ac_charge_limit",
                "unavailable",
                {"unit_of_measurement": "W", "min": 0, "max": 0},
            ),
        }
    )
    hass.states._states.pop("select.solaredge_storage_control_mode")
    hass.states._states.pop("number.solaredge_storage_charge_limit")
    for entity_id in list(hass.states._states):
        if entity_id.startswith(
            ("select.solaredge_", "number.solaredge_", "switch.solaredge_")
        ) and "_i1_" not in entity_id:
            state = hass.states._states.pop(entity_id)
            state.entity_id = entity_id.replace("solaredge_", "solaredge_i1_", 1)
            hass.states._states[state.entity_id] = state
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    assert controller._control_entity_map["storage_control_mode"] == (
        "select.solaredge_i1_storage_control_mode"
    )
    assert controller._control_entity_map["charge_power_limit"] == (
        "number.solaredge_i1_storage_charge_limit"
    )
    assert asyncio.run(controller.force_charge(duration_minutes=30, power_w=4200))
    called_entities = {call[2]["entity_id"] for call in hass.services.calls}
    assert "select.solaredge_i1_storage_control_mode" in called_entities
    assert "number.solaredge_i1_storage_charge_limit" in called_entities
    assert "select.solaredge_i1_limit_control_mode" not in called_entities
    assert "number.solaredge_i1_ac_charge_limit" not in called_entities


def test_solaredge_control_discovery_accepts_trailing_wildcard_prefix():
    hass = _SEHass()
    for entity_id in list(hass.states._states):
        if entity_id.startswith(("select.solaredge_", "number.solaredge_", "switch.solaredge_")):
            state = hass.states._states.pop(entity_id)
            state.entity_id = entity_id.replace("solaredge_", "solaredge_i1_", 1)
            hass.states._states[state.entity_id] = state

    controller = SolarEdgeEnergyController(
        hass,
        entity_prefix="solaredge_i1_*",
    )

    assert asyncio.run(controller.connect())
    assert controller.control_available()
    assert controller._control_entity_map["storage_control_mode"] == (
        "select.solaredge_i1_storage_control_mode"
    )
    assert controller._control_entity_map["charge_power_limit"] == (
        "number.solaredge_i1_storage_charge_limit"
    )


def test_solaredge_control_discovery_rejects_limit_control_mode():
    hass = _SEHass()
    hass.states._states.pop("select.solaredge_storage_control_mode")
    hass.states._states["select.solaredge_i1_limit_control_mode"] = _SEState(
        "select.solaredge_i1_limit_control_mode",
        "Export Control",
        {"options": ["Export Control", "Production Control"]},
    )
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    assert "storage_control_mode" not in controller._control_entity_map
    assert "storage_control_mode" in controller.missing_control_entities()


def test_solaredge_control_discovery_continues_after_unusable_candidate():
    hass = _SEHass()
    hass.states.get("number.solaredge_storage_charge_limit").attributes["max"] = 0
    hass.states._states["number.solaredge_battery_charge_power_limit"] = _SEState(
        "number.solaredge_battery_charge_power_limit",
        "0",
        {"min": 0, "max": 6000},
    )
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    assert controller._control_entity_map["charge_power_limit"] == (
        "number.solaredge_battery_charge_power_limit"
    )


def test_solaredge_control_discovery_keeps_unavailable_remote_controls():
    hass = _SEHass()
    for entity_id in (
        "select.solaredge_storage_control_mode",
        "select.solaredge_storage_command_mode",
        "number.solaredge_storage_charge_limit",
        "number.solaredge_storage_discharge_limit",
        "number.solaredge_storage_command_timeout",
    ):
        hass.states.get(entity_id).state = "unavailable"
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    assert controller.control_available()
    assert controller.missing_control_entities() == []


def test_solaredge_control_discovery_rejects_ac_charge_energy_limit():
    hass = _SEHass()
    hass.states._states.pop("number.solaredge_storage_charge_limit")
    hass.states._states["number.solaredge_i1_storage_ac_charge_limit"] = _SEState(
        "number.solaredge_i1_storage_ac_charge_limit",
        "1000",
        {"unit_of_measurement": "kWh", "min": 0, "max": 100000000},
    )
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    assert "charge_power_limit" not in controller._control_entity_map


def test_solaredge_control_discovery_keeps_usable_ac_charge_limit_fallback():
    hass = _SEHass()
    hass.states._states.pop("number.solaredge_storage_charge_limit")
    hass.states._states["number.solaredge_ac_charge_limit"] = _SEState(
        "number.solaredge_ac_charge_limit",
        "0",
        {"min": 0, "max": 6000},
    )
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    assert controller._control_entity_map["charge_power_limit"] == (
        "number.solaredge_ac_charge_limit"
    )


def test_solaredge_startup_readiness_rejects_unavailable_and_accepts_zeroes():
    hass = _SEHass()
    hass.states.get("sensor.solaredge_b1_dc_power").state = "unavailable"
    unavailable = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    assert unavailable.get_status()["telemetry_ready"] is False

    zero_hass = _SEHass()
    zero_hass.states.get("sensor.solaredge_b1_state_of_energy").state = "0"
    zero_hass.states.get("sensor.solaredge_b1_dc_power").state = "0"
    zero = SolarEdgeEnergyController(zero_hass, entity_prefix="solaredge")
    assert zero.get_status()["telemetry_ready"] is True


def test_solaredge_energy_bridge_discovers_remote_command_mode_alias():
    hass = _SEHass()
    state = hass.states._states.pop("select.solaredge_storage_command_mode")
    state.entity_id = "select.solaredge_remote_command_mode"
    hass.states._states[state.entity_id] = state
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    assert controller.control_available()
    assert controller._control_entity_map["storage_command_mode"] == (
        "select.solaredge_remote_command_mode"
    )

    assert asyncio.run(controller.force_charge(duration_minutes=30, power_w=4200))
    assert ("select", "select_option", {
        "entity_id": "select.solaredge_remote_command_mode",
        "option": "Charge",
    }) in hass.services.calls


def test_solaredge_force_charge_writes_remote_charge_entities_and_restores():
    hass = _SEHass()
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    assert asyncio.run(controller.force_charge(duration_minutes=30, power_w=4200))

    assert ("select", "select_option", {
        "entity_id": "select.solaredge_storage_control_mode",
        "option": "Remote Control",
    }) in hass.services.calls
    assert ("number", "set_value", {
        "entity_id": "number.solaredge_storage_command_timeout",
        "value": 1800.0,
    }) in hass.services.calls
    assert ("number", "set_value", {
        "entity_id": "number.solaredge_storage_charge_limit",
        "value": 4200.0,
    }) in hass.services.calls
    assert ("select", "select_option", {
        "entity_id": "select.solaredge_storage_command_mode",
        "option": "Charge",
    }) in hass.services.calls

    assert asyncio.run(controller.restore_normal())
    assert hass.states.get("select.solaredge_storage_control_mode").state == (
        "Maximize Self Consumption"
    )
    assert hass.states.get("select.solaredge_storage_command_mode").state == "Stop"


@pytest.mark.parametrize(
    "policy_entity_id",
    [
        "select.solaredge_i1_ac_charge_policy",
        "select.solaredge_storage_ac_charge_policy",
    ],
)
def test_solaredge_force_charge_uses_grid_command_and_ac_policy_entities(
    policy_entity_id,
):
    hass = _SEHass()
    command_mode = hass.states.get("select.solaredge_storage_command_mode")
    command_mode.state = "Solar Power Only (Off)"
    command_mode.attributes["options"] = [
        "Solar Power Only (Off)",
        "Charge from Clipped Solar Power",
        "Charge from Solar Power",
        "Charge from Solar Power and Grid",
        "Discharge to Maximize Export",
        "Discharge to Minimize Import",
        "Maximize Self Consumption",
    ]
    hass.states._states.pop("switch.solaredge_allow_grid_charge")
    hass.states._states[policy_entity_id] = _SEState(
        policy_entity_id,
        "Disabled",
        {
            "options": [
                "Disabled",
                "Always Allowed",
                "Fixed Energy Limit",
                "Percent of Production",
            ]
        },
    )
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    assert asyncio.run(controller.force_charge(duration_minutes=30, power_w=4200))

    assert controller._control_entity_map["allow_grid_charge"] == policy_entity_id
    assert hass.states.get(policy_entity_id).state == "Always Allowed"
    assert hass.states.get("select.solaredge_storage_command_mode").state == (
        "Charge from Solar Power and Grid"
    )

    assert asyncio.run(controller.restore_normal())
    assert hass.states.get(policy_entity_id).state == "Disabled"
    assert hass.states.get("select.solaredge_storage_command_mode").state == (
        "Solar Power Only (Off)"
    )


def test_solaredge_force_charge_halts_when_optional_ac_policy_fails():
    hass = _SEHass()
    command_mode = hass.states.get("select.solaredge_storage_command_mode")
    command_mode.state = "Maximize Self Consumption"
    command_mode.attributes["options"] = [
        "Charge from Clipped Solar Power",
        "Charge from Solar Power and Grid",
        "Maximize Self Consumption",
    ]
    hass.states._states.pop("switch.solaredge_allow_grid_charge")
    policy_entity_id = "select.solaredge_i1_ac_charge_policy"
    hass.states._states[policy_entity_id] = _SEState(
        policy_entity_id,
        "Disabled",
        {"options": ["Disabled", "Always Allowed"]},
    )
    hass.services = _SEFailingServices(hass.states, policy_entity_id)
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    controller.WRITE_CONFIRM_TIMEOUT_SECONDS = 0

    assert asyncio.run(controller.connect())
    assert not asyncio.run(controller.force_charge(duration_minutes=30, power_w=4200))
    assert hass.services.calls[-1][2]["entity_id"] == policy_entity_id
    assert controller.control_health == "reconciliation_required"
    assert (
        hass.states.get("select.solaredge_storage_command_mode").state
        == "Maximize Self Consumption"
    )


def test_solaredge_force_charge_halts_when_required_ac_policy_fails():
    hass = _SEHass()
    hass.states._states.pop("switch.solaredge_allow_grid_charge")
    policy_entity_id = "select.solaredge_i1_ac_charge_policy"
    hass.states._states[policy_entity_id] = _SEState(
        policy_entity_id,
        "Disabled",
        {"options": ["Disabled", "Always Allowed"]},
    )
    hass.services = _SEFailingServices(hass.states, policy_entity_id)
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    controller.WRITE_CONFIRM_TIMEOUT_SECONDS = 0

    assert asyncio.run(controller.connect())
    assert not asyncio.run(controller.force_charge(duration_minutes=30, power_w=4200))
    assert (
        hass.states.get("select.solaredge_storage_control_mode").state
        == "Remote Control"
    )
    assert hass.services.calls[-1][2]["entity_id"] == policy_entity_id
    assert (
        controller._saved_control_state["storage_control_mode"]
        == "Maximize Self Consumption"
    )


def test_solaredge_force_charge_rejects_timeout_even_if_state_is_reflected():
    hass = _SEHass()
    command_entity_id = "select.solaredge_storage_command_mode"
    hass.services = _SEFailingServices(
        hass.states,
        command_entity_id,
        reflect_delay=3.1,
    )
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    assert not asyncio.run(controller.force_charge(duration_minutes=30, power_w=4200))
    assert controller.last_mutation["outcome"] == "unknown"
    assert hass.services.calls[-1][2]["entity_id"] == command_entity_id


def test_solaredge_force_charge_rejects_number_timeout_even_if_state_is_reflected():
    hass = _SEHass()
    timeout_entity_id = "number.solaredge_storage_command_timeout"
    hass.services = _SEFailingServices(
        hass.states,
        timeout_entity_id,
        reflect_delay=0.01,
    )
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    assert not asyncio.run(controller.force_charge(duration_minutes=30, power_w=4200))
    assert controller.last_mutation["outcome"] == "unknown"
    assert hass.services.calls[-1][2]["entity_id"] == timeout_entity_id


def test_solaredge_stale_dispatch_is_rejected_before_mutation():
    hass = _SEHass()
    command_mode = hass.states.get("select.solaredge_storage_command_mode")
    command_mode.state = "Charge from Solar Power and Grid"
    command_mode.attributes["options"] = [
        "Solar Power Only (Off)",
        "Charge from Solar Power and Grid",
        "Maximize Self Consumption",
    ]
    hass.states.get("number.solaredge_storage_command_timeout").state = "5400"
    hass.states._states.pop("switch.solaredge_allow_grid_charge")
    policy_entity_id = "select.solaredge_i1_ac_charge_policy"
    hass.states._states[policy_entity_id] = _SEState(
        policy_entity_id,
        "Disabled",
        {"options": ["Disabled", "Always Allowed"]},
    )
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    assert not asyncio.run(controller.force_charge(duration_minutes=30, power_w=4200))
    assert hass.services.calls == []
    assert controller.last_mutation["outcome"] == "rejected"


def test_solaredge_charge_alias_does_not_match_discharge_option():
    hass = _SEHass()
    command_mode = hass.states.get("select.solaredge_storage_command_mode")
    command_mode.state = "Discharge to Maximize Export"
    command_mode.attributes["options"] = ["Discharge to Maximize Export"]
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")

    assert (
        controller._match_select_option(
            "select.solaredge_storage_command_mode", ("charge",)
        )
        is None
    )


def test_solaredge_restore_normal_retains_and_rejects_active_dispatch_snapshot():
    hass = _SEHass()
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    controller._saved_control_state = {
        "storage_control_mode": "Remote Control",
        "storage_command_mode": "Charge",
        "charge_power_limit": "4200",
        "discharge_power_limit": "0",
        "command_timeout": "5400",
        "allow_grid_charge": "on",
    }

    assert not asyncio.run(controller.restore_normal())
    assert hass.services.calls == []
    assert controller._saved_control_state["storage_command_mode"] == "Charge"


def test_solaredge_force_discharge_writes_remote_discharge_entities():
    hass = _SEHass()
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    assert asyncio.run(controller.force_discharge(duration_minutes=15, power_w=3500))

    assert not any(
        call[2]["entity_id"] == "number.solaredge_storage_charge_limit"
        for call in hass.services.calls
    )
    assert (
        "number",
        "set_value",
        {
            "entity_id": "number.solaredge_storage_discharge_limit",
            "value": 3500.0,
        },
    ) in hass.services.calls
    assert (
        "select",
        "select_option",
        {
            "entity_id": "select.solaredge_storage_command_mode",
            "option": "Discharge",
        },
    ) in hass.services.calls


def test_solaredge_backup_reserve_and_hold_soc_use_writable_reserve():
    hass = _SEHass()
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    assert asyncio.run(controller.set_backup_reserve(22))
    assert asyncio.run(controller.get_backup_reserve()) == 22
    assert asyncio.run(controller.set_backup_mode())

    assert ("number", "set_value", {
        "entity_id": "number.solaredge_backup_reserve",
        "value": 55.0,
    }) in hass.services.calls


def test_solaredge_missing_control_entities_keeps_telemetry_but_rejects_dispatch():
    hass = _SEHass(include_control=False)
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    assert not controller.control_available()
    assert controller.missing_control_entities() == [
        "storage_control_mode",
        "storage_command_mode",
        "charge_power_limit",
        "discharge_power_limit",
        "command_timeout",
    ]
    assert not asyncio.run(controller.force_charge(duration_minutes=30, power_w=4200))
    assert hass.services.calls == []


def test_solaredge_benign_msc_timeout_is_not_active_dispatch():
    controller = SolarEdgeEnergyController(_SEHass(), entity_prefix="solaredge")
    controller._saved_control_state = {
        "storage_control_mode": "Remote Control",
        "storage_command_mode": "Maximize Self Consumption",
        "charge_power_limit": "11400",
        "discharge_power_limit": "11400",
        "command_timeout": "3600",
    }
    assert not controller._saved_control_state_contains_active_dispatch()


def test_solaredge_unknown_first_write_halts_without_rollback():
    hass = _SEHass()
    entity = "select.solaredge_storage_control_mode"
    hass.services = _SEFailingServices(hass.states, entity)
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    controller.WRITE_CONFIRM_TIMEOUT_SECONDS = 0
    assert not asyncio.run(controller.force_discharge(15, 2000))
    assert len(hass.services.calls) == 1
    assert controller.control_health == "reconciliation_required"
    assert controller.last_mutation["outcome"] == "unknown"
    assert controller._saved_control_state["storage_command_mode"] == "Stop"
    assert not asyncio.run(controller.restore_normal())
    assert len(hass.services.calls) == 1


@pytest.mark.parametrize(
    "key,value",
    [
        ("number.solaredge_storage_discharge_limit", "nan"),
        ("select.solaredge_storage_command_mode", "unavailable"),
    ],
)
def test_solaredge_complete_preflight_rejects_before_any_write(key, value):
    hass = _SEHass()
    hass.states.get(key).state = value
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    assert not asyncio.run(controller.force_discharge(15, 2000))
    assert hass.services.calls == []
    assert controller.last_mutation["outcome"] == "rejected"
    assert controller.control_health == "ready"


@pytest.mark.parametrize("power", [7000, float("nan"), -1])
def test_solaredge_out_of_range_power_rejected_before_write(power):
    hass = _SEHass()
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    assert not asyncio.run(controller.force_discharge(15, power))
    assert hass.services.calls == []


def test_solaredge_no_substring_grid_charge_fallback():
    hass = _SEHass()
    state = hass.states.get("select.solaredge_storage_command_mode")
    state.attributes["options"] = [
        "Stop",
        "Charge from Clipped Solar Power",
        "Charge from Solar Power",
    ]
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    assert not asyncio.run(controller.force_charge(15, 2000))
    assert hass.services.calls == []


def test_solaredge_unknown_middle_stops_all_waiting_mutators():
    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        entered, release = asyncio.Event(), asyncio.Event()
        service = hass.services.async_call

        async def pause(domain, action, data, blocking=False):
            if data["entity_id"].endswith("command_timeout"):
                hass.services.calls.append((domain, action, data))
                entered.set()
                await release.wait()
                raise TimeoutError("transaction_id mismatch")
            return await service(domain, action, data, blocking)

        hass.services.async_call = pause
        first = asyncio.create_task(controller.force_discharge(15, 2000))
        await entered.wait()
        queued = [
            asyncio.create_task(method())
            for method in [
                controller.restore_normal,
                controller.set_backup_mode,
                lambda: controller.set_backup_reserve(22),
                lambda: controller.force_charge(15, 3000),
            ]
        ]
        await asyncio.sleep(0)
        assert len(hass.services.calls) == 2
        assert not await controller.force_charge(15, 3000, automatic=True)
        release.set()
        assert not await first
        assert not any(await asyncio.gather(*queued))
        assert len(hass.services.calls) == 2
        assert not controller.mutation_active

    asyncio.run(scenario())


@pytest.mark.parametrize("during_confirmation", [False, True])
def test_solaredge_cancellation_latches_and_releases_lock(during_confirmation):
    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        entered = asyncio.Event()
        if during_confirmation:

            async def wait(*args):
                entered.set()
                await asyncio.Future()

            controller._wait_for_reflected_state = wait
        else:

            async def call(domain, service, data, blocking=False):
                hass.services.calls.append((domain, service, data))
                entered.set()
                await asyncio.Future()

            hass.services.async_call = call
        task = asyncio.create_task(controller.force_discharge(15, 2000))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert controller.control_health == "reconciliation_required"
        assert not controller.mutation_active
        assert not await controller.restore_normal()
        assert len(hass.services.calls) == 1

    asyncio.run(scenario())


def test_solaredge_same_inverter_shares_lock_health_baseline():
    async def scenario():
        hass = _SEHass()
        first = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        second = SolarEdgeEnergyController(hass, entity_prefix="solaredge_*")
        assert first._coordinator() is second._coordinator()
        hass.services = _SEFailingServices(
            hass.states, "select.solaredge_storage_control_mode"
        )
        assert not await first.force_discharge(15, 2000)
        assert second.control_health == "reconciliation_required"
        assert second._saved_control_state == first._saved_control_state
        assert not await second.set_backup_reserve(25)
        assert len(hass.services.calls) == 1

    asyncio.run(scenario())


def test_solaredge_separate_inverters_do_not_share_lock():
    async def scenario():
        hass = _SEHass()
        other = _SEHass()
        for entity, state in list(other.states._states.items()):
            state.entity_id = entity.replace("solaredge", "other")
            hass.states._states[state.entity_id] = state
        first = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        second = SolarEdgeEnergyController(hass, entity_prefix="other")
        async with first._coordinator().lock:
            assert await second.force_discharge(15, 2000)
        assert first.generation == 0

    asyncio.run(scenario())


def test_solaredge_reflection_failure_is_unknown():
    hass = _SEHass()

    async def no_reflection(domain, service, data, blocking=False):
        hass.services.calls.append((domain, service, data))

    hass.services.async_call = no_reflection
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    controller.WRITE_CONFIRM_TIMEOUT_SECONDS = 0
    assert not asyncio.run(controller.force_discharge(15, 2000))
    assert len(hass.services.calls) == 1
    assert controller.last_mutation["outcome"] == "unknown"


def test_solaredge_restore_only_owned_fields_and_renew_equal_timeout():
    hass = _SEHass()
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    assert asyncio.run(controller.force_discharge(15, 2000))
    first = len(hass.services.calls)
    assert asyncio.run(controller.force_discharge(15, 2000))
    assert [call[2]["entity_id"] for call in hass.services.calls[first:]] == [
        "number.solaredge_storage_command_timeout"
    ]
    first = len(hass.services.calls)
    assert asyncio.run(controller.restore_normal())
    restored = {call[2]["entity_id"] for call in hass.services.calls[first:]}
    assert "number.solaredge_backup_reserve" not in restored
    assert "switch.solaredge_allow_grid_charge" not in restored
    assert "number.solaredge_storage_charge_limit" not in restored
    first = len(hass.services.calls)
    assert asyncio.run(controller.restore_normal())
    assert len(hass.services.calls) == first


def test_solaredge_restore_preserves_kw_native_baseline():
    hass = _SEHass()
    state = hass.states.get("number.solaredge_storage_discharge_limit")
    state.state = "5.5"
    state.attributes.update(unit_of_measurement="kW", max=6)
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    assert asyncio.run(controller.force_discharge(15, 2000))
    assert state.state == "2.0"
    assert asyncio.run(controller.restore_normal())
    assert state.state == "5.5"


def test_solaredge_restore_external_change_rejected_without_writes():
    hass = _SEHass()
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    assert asyncio.run(controller.force_discharge(15, 2000))
    hass.states.get("number.solaredge_storage_discharge_limit").state = "3000"
    count = len(hass.services.calls)
    assert not asyncio.run(controller.restore_normal())
    assert len(hass.services.calls) == count
    assert controller._saved_control_state


def test_solaredge_write_ahead_record_precedes_service_and_restart_blocks():
    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        original = hass.services.async_call

        async def call(domain, service, data, blocking=False):
            store = controller._coordinator().store
            assert store.data["in_progress"] is True
            assert store.data["baseline"]
            return await original(domain, service, data, blocking)

        hass.services.async_call = call
        assert await controller.force_discharge(15, 2000)
        store = controller._coordinator().store
        hass._powersync_solaredge_controls.clear()
        restarted = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        restarted._create_store = lambda identity: store
        await restarted.connect()
        assert restarted.control_health == "reconciliation_required"
        before = len(hass.services.calls)
        assert not await restarted.force_charge(15, 2000)
        assert len(hass.services.calls) == before

    asyncio.run(scenario())


def test_solaredge_journal_failure_prevents_first_write():
    hass = _SEHass()
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    store = _MemoryStore()

    async def fail(data):
        raise OSError("disk full")

    store.async_save = fail
    controller._create_store = lambda identity: store
    assert not asyncio.run(controller.force_discharge(15, 2000))
    assert hass.services.calls == []
    assert controller.control_health == "reconciliation_required"


def test_solaredge_unknown_survives_restart_without_replay():
    hass = _SEHass()
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    hass.services = _SEFailingServices(
        hass.states, "number.solaredge_storage_command_timeout"
    )
    assert not asyncio.run(controller.force_discharge(15, 2000))
    store = controller._coordinator().store
    baseline = controller._saved_control_state.copy()
    hass._powersync_solaredge_controls.clear()
    restarted = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    restarted._create_store = lambda identity: store
    assert asyncio.run(restarted.connect())
    assert restarted.control_health == "reconciliation_required"
    assert restarted._saved_control_state == baseline
    count = len(hass.services.calls)
    assert not asyncio.run(restarted.restore_normal())
    assert len(hass.services.calls) == count


def test_solaredge_restore_already_baseline_clears_owned_fields():
    hass = _SEHass()
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    assert asyncio.run(controller.force_discharge(15, 2000))
    for key, value in controller._saved_control_state.items():
        hass.states.get(controller._control_entity_map[key]).state = value
    count = len(hass.services.calls)
    assert asyncio.run(controller.restore_normal())
    assert controller._coordinator().owned == {}
    assert controller._saved_control_state is None
    assert len(hass.services.calls) == count
    assert asyncio.run(controller.restore_normal())


def test_solaredge_reserve_rejects_unsaved_active_dispatch():
    hass = _SEHass()
    hass.states.get("select.solaredge_storage_command_mode").state = "Charge"
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    assert not asyncio.run(controller.set_backup_reserve(25))
    assert hass.services.calls == []


def test_solaredge_explicit_grid_charge_omits_unsupported_optional_policy():
    hass = _SEHass()
    command = hass.states.get("select.solaredge_storage_command_mode")
    command.attributes["options"].append("Charge from Solar Power and Grid")
    hass.states._states.pop("switch.solaredge_allow_grid_charge")
    entity = "select.solaredge_storage_ac_charge_policy"
    hass.states._states[entity] = _SEState(
        entity, "Disabled", {"options": ["Disabled", "Fixed Energy Limit"]}
    )
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    assert asyncio.run(controller.force_charge(15, 2000))
    assert not any(call[2]["entity_id"] == entity for call in hass.services.calls)
    assert command.state == "Charge from Solar Power and Grid"


def test_solaredge_restore_journal_failure_retains_baseline():
    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        assert await controller.force_discharge(15, 2000)
        baseline = dict(controller._saved_control_state)
        store = controller._coordinator().store
        save = store.async_save

        async def fail_final(data):
            if not data["in_progress"]:
                raise OSError("journal failure")
            await save(data)

        store.async_save = fail_final
        assert not await controller.restore_normal()
        assert controller._saved_control_state == baseline
        assert controller.control_health == "reconciliation_required"

    asyncio.run(scenario())


def test_solaredge_external_unknown_blocks_storage_control():
    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")

        async def callback():
            return False

        assert not await controller.run_external_mutation(callback)
        assert controller.control_health == "reconciliation_required"
        assert not await controller.force_discharge(15, 2000)
        assert hass.services.calls == []

    asyncio.run(scenario())


@pytest.mark.parametrize("curtailed", [False, True])
@pytest.mark.parametrize("permission_lost_during_save", [False, True])
def test_solaredge_curtailment_permission_rejection_does_not_latch(
    curtailed, permission_lost_during_save
):
    """A denied runtime request must not become an uncertain inverter write."""
    import ast
    import logging
    from unittest.mock import AsyncMock

    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        session = controller._coordinator()
        await controller._load_session(session)
        allowed = permission_lost_during_save
        save = session.store.async_save

        async def revoke_during_save(data):
            nonlocal allowed
            await save(data)
            if data.get("in_progress"):
                allowed = False

        session.store.async_save = revoke_during_save
        direct = types.SimpleNamespace(
            curtail=AsyncMock(return_value=True),
            restore=AsyncMock(return_value=True),
            disconnect=AsyncMock(),
        )
        entry_data = {
            "solaredge_coordinator": controller,
            "solaredge_curtailment_state": "curtailed" if curtailed else "normal",
        }
        hass.data = {"power_sync": {"entry": entry_data}}
        namespace = {
            "hass": hass,
            "entry": types.SimpleNamespace(entry_id="entry", options={"enabled": True}, data={}),
            "DOMAIN": "power_sync",
            "CONF_SOLAREDGE_DC_CURTAILMENT_ENABLED": "enabled",
            "battery_connection_profile": types.SimpleNamespace(profile_id="solaredge_composite"),
            "_LOGGER": logging.getLogger(__name__),
            "_get_solaredge_curtailment_controller": lambda _: direct,
            "_direct_dc_curtailment_write_allowed": lambda: allowed,
            "_solaredge_force_dispatch_active": lambda _: False,
            "export_earnings_are_uneconomic": lambda *_: not curtailed,
            "math": __import__("math"),
        }
        source = ROOT / "__init__.py"
        from test_tesla_local_settings import load_function
        namespace["_update_powerwall_store"] = load_function(source, "_update_powerwall_store", {"asyncio": asyncio})
        setup = next(n for n in ast.parse(source.read_text()).body if getattr(n, "name", None) == "async_setup_entry")
        for name in ("_solaredge_curtailment_write", "handle_solaredge_curtailment"):
            node = next(n for n in setup.body if getattr(n, "name", None) == name)
            exec(compile(ast.Module(body=[node], type_ignores=[]), str(source), "exec"), namespace)

        await namespace["handle_solaredge_curtailment"](feedin_price=-10 if curtailed else 26, import_price=-1)
        direct.curtail.assert_not_awaited()
        direct.restore.assert_not_awaited()
        assert controller.control_health == "ready"
        assert controller.last_mutation["outcome"] == "rejected"
        assert controller.last_mutation["possibly_transmitted"] is False
        assert session.pending_mutation is None
        assert not session.store.data["in_progress"]
        assert entry_data["solaredge_curtailment_state"] == ("curtailed" if curtailed else "normal")
        # A restart after a definite rejection must not resurrect an uncertain journal.
        hass._powersync_solaredge_controls.clear()
        restarted = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        restarted._create_store = lambda _: session.store
        assert await restarted.connect()
        assert restarted.control_health == "ready"
        assert restarted.last_mutation["possibly_transmitted"] is False
        entry_data["solaredge_coordinator"] = restarted
        # Re-enabling permission can perform one ordinary request without reconciliation.
        allowed = True
        session.store.async_save = save
        await namespace["handle_solaredge_curtailment"](feedin_price=-10 if curtailed else 26, import_price=-1)
        (direct.restore if curtailed else direct.curtail).assert_awaited_once()
        assert controller.control_health == "ready"
        assert entry_data["solaredge_curtailment_state"] == ("normal" if curtailed else "curtailed")

    asyncio.run(scenario())


def test_solaredge_rejected_external_journal_failure_still_blocks_control():
    from unittest.mock import AsyncMock

    async def scenario():
        controller = SolarEdgeEnergyController(_SEHass(), entity_prefix="solaredge")
        session = controller._coordinator()
        await controller._load_session(session)
        save = session.store.async_save

        async def fail_final_save(data):
            if not data["in_progress"]:
                raise OSError("journal unavailable")
            await save(data)

        session.store.async_save = fail_final_save
        callback = AsyncMock(return_value=True)
        assert not await controller.run_external_mutation(callback, write_allowed=lambda: False)
        callback.assert_not_awaited()
        assert controller.control_health == "reconciliation_required"
        assert controller.last_mutation["possibly_transmitted"] is False
        assert session.store.data["in_progress"] is True

    asyncio.run(scenario())


def test_solaredge_direct_write_typeerror_is_not_retried():
    class Client:
        connected = True

        def __init__(self):
            self.calls = 0

        async def write_register(self, address, value, slave=1):
            self.calls += 1
            raise TypeError("failure after possible transmission")

    controller = SolarEdgeController(host="test")
    controller._client = Client()
    controller._connected = True
    assert not asyncio.run(controller.restore())
    assert controller._client.calls == 1


def test_solaredge_entity_rename_keeps_physical_journal_identity():
    hass = _SEHass()
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    entry = types.SimpleNamespace(
        config_entry_id="hub", unique_id="inverter_serial_storage_command_mode"
    )
    controller._registry_entry = lambda entity: entry
    first = controller._coordinator()
    first.health = "reconciliation_required"
    controller._control_entity_map["storage_command_mode"] = (
        "select.renamed_storage_command"
    )
    assert controller._coordinator() is first
    assert controller.control_health == "reconciliation_required"


def test_solaredge_cross_inverter_control_map_rejected():
    hass = _SEHass()
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")

    def registry(entity):
        return types.SimpleNamespace(
            config_entry_id="hub",
            unique_id=entity,
            device_id="i2" if entity and entity.endswith("discharge_limit") else "i1",
            platform="test",
        )

    controller._registry_entry = registry
    assert not asyncio.run(controller.force_discharge(15, 2000))
    assert hass.services.calls == []


def test_solaredge_newly_owned_field_captures_current_baseline():
    hass = _SEHass()
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    assert asyncio.run(controller.set_backup_reserve(20))
    hass.states.get("number.solaredge_storage_discharge_limit").state = "4500"
    assert asyncio.run(controller.force_discharge(15, 2000))
    assert asyncio.run(controller.restore_normal())
    assert hass.states.get("number.solaredge_storage_discharge_limit").state == "4500.0"
    assert hass.states.get("number.solaredge_backup_reserve").state == "15.0"


@pytest.mark.parametrize(
    ("readback", "reason"),
    [
        (None, "fresh_storage_unavailable"),
        ("active", "storage_command_active"),
        ("mismatch", "baseline_mismatch"),
        ("baseline", "native_self_consumption"),
    ],
)
def test_solaredge_reconcile_requires_fresh_matching_benign_baseline(readback, reason):
    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        hass.services = _SEFailingServices(
            hass.states, "select.solaredge_storage_control_mode"
        )
        assert not await controller.force_discharge(15, 2000)
        snapshot = dict(controller._saved_control_state)
        if readback == "active":
            snapshot["storage_command_mode"] = "Charge"
            snapshot["storage_control_mode"] = "Remote Control"
        elif readback == "mismatch":
            snapshot["backup_reserve"] = "30"

        async def fresh():
            return None if readback is None else snapshot

        controller._fresh_storage_state = fresh
        count = len(hass.services.calls)
        assert await controller.reconcile() is (readback == "baseline")
        assert len(hass.services.calls) == count
        assert controller.control_health == (
            "ready" if readback == "baseline" else "reconciliation_required"
        )
        assert controller._coordinator().last_reconciliation["reason"] == reason
        assert controller._coordinator().last_reconciliation["outcome"] == (
            "confirmed" if readback == "baseline" else "blocked"
        )
        assert controller.get_status()["last_reconciliation"]["reason"] == reason
        if readback == "mismatch":
            assert controller._coordinator().last_reconciliation["field"] == "backup_reserve"

    asyncio.run(scenario())


def test_solaredge_storage_reconcile_still_needs_a_readback_after_external_unknown():
    """An unresolved limit no longer short-circuits, but cannot skip the readback."""

    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")

        async def callback():
            return False

        assert not await controller.run_external_mutation(callback)

        async def fresh():
            return None

        controller._fresh_storage_state = fresh
        assert not await controller.reconcile()
        assert controller.control_health == "reconciliation_required"
        assert (
            controller._coordinator().last_reconciliation["reason"]
            == "fresh_storage_unavailable"
        )

    asyncio.run(scenario())


def test_solaredge_reconcile_releases_an_indeterminate_active_power_write():
    """Discord #70: containment on an uncertain limit write had no exit at all.

    reconcile_result() refused while last_mutation was an ``active_power``
    record, and nothing else could replace that record, so the service could
    never clear it and the journal replayed the same trap on every restart.
    """

    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        assert await controller.force_discharge(15, 2000)
        baseline = dict(controller._saved_control_state)

        async def callback():
            return False

        # An indeterminate limit write contains control, as designed.
        assert not await controller.run_external_mutation(callback)
        assert controller.control_health == "reconciliation_required"
        assert controller._coordinator().last_mutation["operation"] == "active_power"
        assert controller._coordinator().last_mutation["outcome"] == "unknown"

        # Survives a restart: a fresh controller replays the same journal.
        restarted = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        assert restarted.control_health != "ready"

        async def fresh():
            return baseline

        restarted._fresh_storage_state = fresh
        assert await restarted.reconcile()
        assert restarted.control_health == "ready"
        assert (
            restarted._coordinator().last_reconciliation["reason"]
            == "active_power_limit_deferred_to_curtailment_check"
        )
        # The release write that containment used to block indefinitely can run.
        async def succeed():
            return True

        assert await restarted.run_external_mutation(succeed)
        assert restarted.control_health == "ready"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("determinate", "expected_health", "expected_outcome"),
    [
        (True, "ready", "rejected"),
        (False, "reconciliation_required", "unknown"),
    ],
)
def test_solaredge_determinate_limit_failure_does_not_contain_control(
    determinate, expected_health, expected_outcome
):
    """Discord #70: a write that provably changed nothing must stay releasable.

    A refused TCP connect on a Modbus port shared with solaredge_modbus_multi
    returned False from the actuator, which was recorded as an uncertain write.
    Containment then blocked the five-minute *release* as hard as the
    application, stranding the inverter at a 0% active power limit.
    """

    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")

        async def callback():
            return False

        assert not await controller.run_external_mutation(
            callback, determinate=lambda: determinate
        )
        assert controller.control_health == expected_health
        assert controller._coordinator().last_mutation["outcome"] == expected_outcome

        # The next five-minute tick must be able to retry the release.
        async def succeed():
            return True

        assert await controller.run_external_mutation(
            succeed, determinate=lambda: False
        ) is (determinate is True)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("failure", "determinate"),
    [
        ("not_connected", True),
        ("no_client", True),
        ("rejected", True),
        ("no_response", False),
        ("raised", False),
    ],
)
def test_solaredge_limit_write_reports_whether_the_limit_is_unchanged(
    failure, determinate
):
    """Only positive evidence that nothing changed may downgrade containment."""

    class _Result:
        def __init__(self, error):
            self._error = error

        def isError(self):
            return self._error

    class _Client:
        def __init__(self, outcome):
            self.connected = True
            self._outcome = outcome

        async def write_register(self, **kwargs):
            if self._outcome == "raised":
                raise OSError("connection reset mid-write")
            return None if self._outcome == "no_response" else _Result(True)

        def close(self):
            self.connected = False

    async def scenario():
        controller = SolarEdgeController(host="", rated_power_w=5000)
        controller._slave_in_client = True
        if failure == "not_connected":
            async def refuse():
                return False

            controller.connect = refuse
        else:
            controller._connected = True
            controller._client = (
                None if failure == "no_client" else _Client(failure)
            )

        assert not await controller._set_active_power_limit(100)
        assert controller.last_limit_write_was_determinate() is determinate

    asyncio.run(scenario())


def test_solaredge_native_readback_conversion():
    hass = _SEHass()
    hass.states.get("number.solaredge_storage_discharge_limit").attributes[
        "unit_of_measurement"
    ] = "kW"
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    controller._ensure_entity_map()
    assert controller._native_readback(
        {
            "charge_power_limit": 2000,
            "discharge_power_limit": 5500,
            "allow_grid_charge": "Disabled",
        }
    ) == {
        "charge_power_limit": 2000,
        "discharge_power_limit": 5.5,
        "allow_grid_charge": "off",
    }


def test_solaredge_restore_without_baseline_cannot_claim_external_dispatch_stopped():
    hass = _SEHass()
    hass.states.get("select.solaredge_storage_command_mode").state = "Charge"
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    assert not asyncio.run(controller.restore_normal())
    assert hass.services.calls == []


def test_solaredge_stale_timer_generation_does_not_restore_new_dispatch():
    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        assert await controller.force_discharge(15, 2000)
        previous = controller.generation
        assert await controller.force_charge(15, 3000)
        count = len(hass.services.calls)
        assert not await controller.restore_normal(expected_generation=previous)
        assert len(hass.services.calls) == count

    asyncio.run(scenario())


def test_solaredge_successful_dispatches_are_contiguous():
    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        entered, release = asyncio.Event(), asyncio.Event()
        service = hass.services.async_call

        async def pause(domain, action, data, blocking=False):
            if not entered.is_set():
                entered.set()
                await release.wait()
            return await service(domain, action, data, blocking)

        hass.services.async_call = pause
        first = asyncio.create_task(controller.force_discharge(15, 2000))
        await entered.wait()
        second = asyncio.create_task(controller.force_charge(15, 3000))
        await asyncio.sleep(0)
        assert hass.services.calls == []
        release.set()
        assert all(await asyncio.gather(first, second))
        commands = [
            call[2].get("option")
            for call in hass.services.calls
            if call[2]["entity_id"].endswith("storage_command_mode")
        ]
        assert commands == ["Discharge", "Charge"]
        first_command_index = next(
            index
            for index, call in enumerate(hass.services.calls)
            if call[2].get("option") == "Discharge"
        )
        assert all(
            call[2].get("value") != 3000
            for call in hass.services.calls[:first_command_index]
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["preflight", "confirmation"])
def test_solaredge_supported_multi_requires_fresh_register_reads(failure):
    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        def registry(entity):
            return types.SimpleNamespace(config_entry_id="hub", unique_id=entity, device_id="i1", platform="solaredge_modbus_multi")
        controller._registry_entry = registry
        controller._ensure_entity_map()
        snapshot = {key: hass.states.get(entity).state for key, entity in controller._control_entity_map.items()}
        reads = 0
        async def fresh():
            nonlocal reads
            reads += 1
            return snapshot if reads == 1 and failure == "confirmation" else None
        controller._fresh_storage_state = fresh
        assert not await controller.force_discharge(15, 2000)
        assert len(hass.services.calls) == (1 if failure == "confirmation" else 0)
        assert controller.last_mutation["outcome"] == ("unknown" if failure == "confirmation" else "rejected")
    asyncio.run(scenario())


def test_solaredge_stale_unchanged_mode_rejected_before_write():
    async def scenario():
        hass = _SEHass()
        hass.states.get("select.solaredge_storage_control_mode").state = "Remote Control"
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        controller._registry_entry = lambda entity: types.SimpleNamespace(config_entry_id="hub", unique_id=entity, device_id="i1", platform="solaredge_modbus_multi")
        controller._ensure_entity_map()
        snapshot = {key: hass.states.get(entity).state for key, entity in controller._control_entity_map.items()}
        snapshot["storage_control_mode"] = "Maximize Self Consumption"
        async def fresh():
            return snapshot
        controller._fresh_storage_state = fresh
        assert not await controller.force_discharge(15, 2000)
        assert hass.services.calls == []
        assert controller.last_mutation["outcome"] == "rejected"
    asyncio.run(scenario())


def test_solaredge_physical_identity_survives_entry_recreation(monkeypatch):
    hass = _SEHass()
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    device = types.SimpleNamespace(identifiers={("solaredge_modbus_multi", "model_serial")})
    dr = types.ModuleType("homeassistant.helpers.device_registry")
    dr.async_get = lambda hass: types.SimpleNamespace(async_get=lambda device_id: device)
    helpers = types.ModuleType("homeassistant.helpers")
    helpers.device_registry = dr
    monkeypatch.setitem(sys.modules, "homeassistant.helpers", helpers)
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.device_registry", dr)
    entry = types.SimpleNamespace(config_entry_id="old", unique_id="model_serial_storage_command_mode", device_id="old_device", platform="solaredge_modbus_multi")
    controller._registry_entry = lambda entity: entry
    session = controller._coordinator()
    session.health = "reconciliation_required"
    entry.config_entry_id = "new"
    entry.device_id = "new_device"
    replacement = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    replacement._registry_entry = lambda entity: entry
    assert replacement._coordinator() is session


def test_solaredge_cancelled_reconciliation_save_keeps_containment():
    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        hass.services = _SEFailingServices(hass.states, "select.solaredge_storage_control_mode")
        assert not await controller.force_discharge(15, 2000)
        baseline = dict(controller._saved_control_state)
        async def fresh():
            return baseline
        controller._fresh_storage_state = fresh
        saving = asyncio.Event()
        async def save(data):
            saving.set()
            await asyncio.Future()
        controller._coordinator().store.async_save = save
        pending = dict(controller._coordinator().pending_mutation)
        task = asyncio.create_task(controller.reconcile())
        await saving.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert controller.control_health == "reconciliation_required"
        assert controller.last_mutation["outcome"] == "unknown"
        assert controller._saved_control_state == baseline
        assert controller._coordinator().pending_mutation == pending
        assert not controller.mutation_active
    asyncio.run(scenario())


def test_solaredge_missing_timeout_disables_dispatch_capability():
    hass = _SEHass()
    hass.states._states.pop("number.solaredge_storage_command_timeout")
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    assert asyncio.run(controller.connect())
    assert not controller.control_available()
    assert controller.missing_control_entities() == ["command_timeout"]
    assert not asyncio.run(controller.force_discharge(15, 500))
    assert hass.services.calls == []


def _native_controller_with_optional_readback(hass, omitted):
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    controller._ensure_entity_map()
    controller._registry_entry = lambda entity: types.SimpleNamespace(
        platform="solaredge_modbus_multi", config_entry_id="hub",
        device_id="inverter", unique_id=entity,
    )

    async def fresh():
        return {
            key: hass.states.get(entity).state
            for key, entity in controller._control_entity_map.items()
            if key not in omitted
        }

    controller._fresh_storage_state = fresh
    return controller


def test_solaredge_discharge_omits_unreadable_optional_baseline():
    hass = _SEHass()
    controller = _native_controller_with_optional_readback(
        hass, {"allow_grid_charge", "backup_reserve"}
    )
    assert asyncio.run(controller.force_discharge(15, 500))
    assert "allow_grid_charge" not in controller._saved_control_state
    assert "backup_reserve" not in controller._saved_control_state
    assert asyncio.run(controller.restore_normal())


def test_solaredge_optional_write_requires_fresh_baseline_before_any_write():
    hass = _SEHass()
    controller = _native_controller_with_optional_readback(hass, {"allow_grid_charge"})
    assert not asyncio.run(controller.force_charge(15, 500))
    assert hass.services.calls == []
    assert controller.last_mutation["outcome"] == "rejected"


def test_solaredge_optional_readback_lost_after_write_remains_unknown():
    hass = _SEHass()
    omitted = set()
    controller = _native_controller_with_optional_readback(hass, omitted)
    original_call = hass.services.async_call

    async def call(domain, service, data, blocking=False):
        await original_call(domain, service, data, blocking)
        if data["entity_id"] == "switch.solaredge_allow_grid_charge":
            omitted.add("allow_grid_charge")

    hass.services.async_call = call
    assert not asyncio.run(controller.force_charge(15, 500))
    assert hass.services.calls[-1][2]["entity_id"] == "switch.solaredge_allow_grid_charge"
    assert controller.control_health == "reconciliation_required"
    assert controller.last_mutation["outcome"] == "unknown"
    assert controller.last_mutation["possibly_transmitted"] is True
    assert "allow_grid_charge" in controller._saved_control_state
    calls = len(hass.services.calls)
    assert not asyncio.run(controller.restore_normal())
    assert len(hass.services.calls) == calls


def test_solaredge_unknown_grid_policy_is_not_coerced_to_switch_off():
    controller = SolarEdgeEnergyController(_SEHass(), entity_prefix="solaredge")
    controller._ensure_entity_map()
    assert controller._native_readback({}) == {}
    assert controller._native_readback({"allow_grid_charge": "Unknown policy"}) == {}


def test_solaredge_missing_owned_optional_readback_rejects_further_writes():
    hass = _SEHass()
    omitted = set()
    controller = _native_controller_with_optional_readback(hass, omitted)
    assert asyncio.run(controller.set_backup_reserve(20))
    omitted.add("backup_reserve")
    calls = len(hass.services.calls)
    assert not asyncio.run(controller.force_discharge(15, 500))
    assert len(hass.services.calls) == calls
    assert controller.last_mutation["outcome"] == "rejected"


@pytest.mark.parametrize("direction", ["charge", "discharge"])
def test_solaredge_reserve_edit_keeps_force_expiry_owned(direction):
    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        assert await getattr(controller, "force_" + direction)(15, 2000)
        owner = controller.generation
        assert await controller.set_backup_reserve(20)
        assert controller.generation == owner + 1
        assert controller.intent_generation == owner
        assert controller._coordinator().store.data["intent_generation"] == owner
        assert await controller.restore_normal(expected_generation=owner)
        assert hass.states.get("select.solaredge_storage_command_mode").state == "Stop"
        assert controller._coordinator().owned == {}
        assert controller._coordinator().store.data["generation"] == owner + 2

    asyncio.run(scenario())


@pytest.mark.parametrize("direction", ["charge", "discharge"])
@pytest.mark.parametrize("cancel", [False, True])
def test_solaredge_failed_reserve_edit_blocks_force_expiry(direction, cancel):
    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        assert await getattr(controller, "force_" + direction)(15, 2000)
        owner = controller.generation
        service = hass.services.async_call

        async def fail(domain, action, data, blocking=False):
            await service(domain, action, data, blocking)
            if cancel:
                raise asyncio.CancelledError()
            raise TimeoutError("reserve acknowledgement lost")

        hass.services.async_call = fail
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await controller.set_backup_reserve(20)
        else:
            assert not await controller.set_backup_reserve(20)
        count = len(hass.services.calls)
        assert not await controller.restore_normal(expected_generation=owner)
        assert len(hass.services.calls) == count
        assert controller.control_health == "reconciliation_required"
        assert controller.last_mutation["outcome"] == "unknown"

    asyncio.run(scenario())


@pytest.mark.parametrize("direction", ["charge", "discharge"])
def test_solaredge_repeated_force_after_reserve_supersedes_expiry(direction):
    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        force = getattr(controller, "force_" + direction)
        assert await force(15, 2000)
        owner = controller.generation
        assert await controller.set_backup_reserve(20)
        assert await force(30, 3000)
        replacement = controller.generation
        count = len(hass.services.calls)
        assert not await controller.restore_normal(expected_generation=owner)
        assert len(hass.services.calls) == count
        assert await controller.restore_normal(expected_generation=replacement)

    asyncio.run(scenario())


def test_solaredge_restored_intent_survives_reserve_but_not_new_force():
    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        assert await controller.restore_normal()
        owner = controller.intent_generation
        assert await controller.set_backup_reserve(20)
        assert await controller.restore_normal(expected_generation=owner)
        owner = controller.intent_generation
        assert await controller.force_charge(15, 2000)
        count = len(hass.services.calls)
        assert not await controller.restore_normal(expected_generation=owner)
        assert len(hass.services.calls) == count

    asyncio.run(scenario())


@pytest.mark.parametrize("legacy_journal", [False, True])
def test_solaredge_intent_journal_reload_does_not_resume_dispatch(legacy_journal):
    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        assert await controller.force_discharge(15, 2000)
        owner = controller.intent_generation
        assert await controller.set_backup_reserve(20)
        store = controller._coordinator().store
        operation = controller.generation
        if legacy_journal:
            store.data.pop("intent_generation")
        hass._powersync_solaredge_controls.clear()
        restarted = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        restarted._create_store = lambda identity: store
        assert await restarted.connect()
        assert restarted.generation == operation
        assert restarted.intent_generation == (operation if legacy_journal else owner)
        assert restarted.control_health == "reconciliation_required"
        writes = len(hass.services.calls)
        assert not await restarted.restore_normal(expected_generation=owner)
        assert len(hass.services.calls) == writes

    asyncio.run(scenario())


@pytest.mark.parametrize("command", [
    "Charge from Clipped Solar Power",
    "Charge from Solar Power",
    "Charge from Solar Power and Grid",
    "Discharge to Maximize Export",
    "Discharge to Minimize Import",
])
@pytest.mark.parametrize("timeout", [0, 5400])
def test_native_active_baseline_rejected_before_force_and_restore(command, timeout):
    hass = _SEHass()
    command_state = hass.states.get("select.solaredge_storage_command_mode")
    command_state.attributes["options"] = [
        "Stop", "Charge from Solar Power and Grid", command,
        "Maximize Self Consumption", "Solar Power Only (Off)",
    ]
    command_state.state = command
    hass.states.get("select.solaredge_storage_control_mode").state = "Remote Control"
    hass.states.get("number.solaredge_storage_discharge_limit").state = "4200"
    hass.states.get("number.solaredge_storage_command_timeout").state = str(timeout)
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    # The containment controller rejects an already-active external baseline
    # before capture or any writes. Also reject a retained active snapshot.
    assert not asyncio.run(controller.force_charge(15, 2000))
    assert hass.services.calls == []
    controller._saved_control_state = {
        "storage_control_mode": "Remote Control",
        "storage_command_mode": command,
        "discharge_power_limit": "4200",
        "command_timeout": str(timeout),
    }
    assert controller._saved_control_state_contains_active_dispatch()
    assert not asyncio.run(controller.restore_normal())
    assert hass.services.calls == []
    assert command_state.state == command


@pytest.mark.parametrize("command", ["Maximize Self Consumption", "Solar Power Only (Off)"])
def test_native_benign_baseline_round_trip_preserves_nonzero_timeout(command):
    hass = _SEHass()
    command_state = hass.states.get("select.solaredge_storage_command_mode")
    command_state.attributes["options"] = [command, "Charge from Solar Power and Grid", "Stop"]
    command_state.state = command
    hass.states.get("select.solaredge_storage_control_mode").state = "Remote Control"
    for field in ("charge_limit", "discharge_limit"):
        hass.states.get(f"number.solaredge_storage_{field}").state = "4200"
    hass.states.get("number.solaredge_storage_command_timeout").state = "3600"
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    assert asyncio.run(controller.force_charge(15, 2000))
    assert asyncio.run(controller.restore_normal())
    assert command_state.state == command
    assert hass.states.get("select.solaredge_storage_control_mode").state == "Remote Control"
    for field in ("charge_limit", "discharge_limit"):
        assert float(hass.states.get(f"number.solaredge_storage_{field}").state) == 4200
    assert float(hass.states.get("number.solaredge_storage_command_timeout").state) == 3600


@pytest.mark.parametrize("remote_fields", [{}, {"command_timeout": 3600}, {"storage_command_mode": "Charge", "discharge_power_limit": 5000}])
def test_native_reconciliation_discards_inapplicable_baseline(remote_fields):
    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        session = controller._coordinator()
        await controller._load_session(session)
        session.health = "reconciliation_required"
        session.baseline = {"storage_control_mode": "Maximize Self Consumption", "discharge_power_limit": 5000}
        session.owned = {"discharge_power_limit": 5000}
        session.last_mutation = {"operation": "force_discharge", "outcome": "unknown"}
        async def fresh():
            return {"storage_control_mode": "Maximize Self Consumption", **remote_fields}
        controller._fresh_storage_state = fresh
        result = await controller.reconcile_result()
        assert result == {"success": True, "control_health": "ready", "reason": "reconciled", "confirmation_source": "fresh_native_self_consumption_poll"}
        assert session.baseline is None
        assert session.owned == {}
        assert session.store.data["baseline"] is None
        assert hass.services.calls == []
        # Modbus Multi operations require each planned field from a fresh poll,
        # even if cached entities still hold the old numeric limits.
        controller._registry_entry = lambda entity: types.SimpleNamespace(platform="solaredge_modbus_multi", device_id="inverter", config_entry_id="upstream")
        async def incomplete():
            return {"storage_control_mode": "Maximize Self Consumption"}
        controller._fresh_storage_state = incomplete
        assert not await controller.force_discharge(15, 2000)
        assert session.baseline is None
        assert hass.services.calls == []
    asyncio.run(scenario())


@pytest.mark.parametrize("reason", ["readback_unavailable", "readback_not_fresh", "identity_mismatch", "upstream_write_busy", "malformed_snapshot"])
def test_reconciliation_preserves_readback_diagnostic_and_safety_record(reason):
    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        session = controller._coordinator()
        await controller._load_session(session)
        session.health = "reconciliation_required"
        session.last_mutation = {"operation": "force_discharge", "outcome": "unknown"}
        old = dict(session.last_mutation)
        async def fresh():
            controller._readback_rejection = (reason, ("command_mode",))
        controller._fresh_storage_state = fresh
        result = await controller.reconcile_result()
        assert result["reason"] == reason
        assert result["fields"] == ["command_mode"]
        assert not result["success"]
        assert session.last_mutation == old
        assert session.health == "reconciliation_required"
        assert hass.services.calls == []
    asyncio.run(scenario())


@pytest.mark.parametrize("mode,command,default,reason", [
    ("Time of Use", "Maximize Self Consumption", "Maximize Self Consumption", "unsupported_storage_mode"),
    ("Backup Only", "Maximize Self Consumption", "Maximize Self Consumption", "unsupported_storage_mode"),
    ("Remote Control", "Charge", "Maximize Self Consumption", "active_command"),
    ("Remote Control", "Maximize Self Consumption", "Charge", "active_command"),
    ("Remote Control", "Maximize Self Consumption", None, "malformed_snapshot"),
])
def test_reconciliation_rejects_active_and_unsupported_modes(mode, command, default, reason):
    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        session = controller._coordinator()
        await controller._load_session(session)
        session.health = "reconciliation_required"
        async def fresh():
            return {"storage_control_mode": mode, "storage_command_mode": command, "storage_default_mode": default}
        controller._fresh_storage_state = fresh
        result = await controller.reconcile_result()
        assert result["reason"] == reason
        assert not result["success"]
        assert session.health == "reconciliation_required"
        assert hass.services.calls == []
    asyncio.run(scenario())


def test_reconciliation_busy_does_not_wait_for_mutation():
    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        session = controller._coordinator()
        async with session.lock:
            result = await controller.reconcile_result()
        assert result["reason"] == "controller_write_busy"
        assert not result["success"]
        assert hass.services.calls == []
    asyncio.run(scenario())


def test_reconciliation_persistence_failure_restores_entire_session():
    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        session = controller._coordinator()
        await controller._load_session(session)
        session.health = "reconciliation_required"
        session.last_mutation = {"operation": "force_discharge", "outcome": "unknown"}
        session.baseline = {"storage_control_mode": "Maximize Self Consumption"}
        session.owned = {"discharge_power_limit": 5000}
        session.pending_mutation = {"operation": "force_discharge", "intended_value": 5000}
        pending = dict(session.pending_mutation)
        before = (session.health, dict(session.last_mutation), dict(session.baseline), dict(session.owned), session.generation, session.intent_generation)
        async def fresh():
            return {"storage_control_mode": "Maximize Self Consumption"}
        async def save(data):
            raise OSError("cannot save")
        controller._fresh_storage_state = fresh
        session.store.async_save = save
        result = await controller.reconcile_result()
        assert result["reason"] == "persistence_failed"
        assert not result["success"]
        assert (session.health, session.last_mutation, session.baseline, session.owned, session.generation, session.intent_generation) == before
        assert session.pending_mutation == pending
        assert hass.services.calls == []
    asyncio.run(scenario())


def test_reconciliation_reports_applicable_baseline_mismatch_without_values():
    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        session = controller._coordinator()
        await controller._load_session(session)
        session.health = "reconciliation_required"
        session.last_mutation = {"operation": "force_discharge", "outcome": "unknown"}
        session.baseline = {"storage_control_mode": "Remote Control", "backup_reserve": 30}
        baseline = dict(session.baseline)
        mutation = dict(session.last_mutation)
        async def fresh():
            return {"storage_control_mode": "Maximize Self Consumption", "backup_reserve": 15}
        controller._fresh_storage_state = fresh
        result = await controller.reconcile_result()
        assert result == {"success": False, "control_health": "reconciliation_required", "reason": "baseline_mismatch", "fields": ["backup_reserve"]}
        assert session.last_mutation == mutation
        assert session.baseline == baseline
        assert hass.services.calls == []
    asyncio.run(scenario())


@pytest.mark.parametrize("blocked,stale", [(False, False), (True, False), (False, True)])
def test_native_restore_without_owned_baseline_is_read_only(blocked, stale):
    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        session = controller._coordinator()
        await controller._load_session(session)
        session.health = "reconciliation_required" if blocked else "ready"
        session.intent_generation = 5
        controller._registry_entry = lambda entity: types.SimpleNamespace(
            platform="solaredge_modbus_multi", device_id="inverter", config_entry_id="upstream"
        )
        hass.states.get("select.solaredge_storage_command_mode").state = "unavailable"
        async def fresh():
            assert session.lock.locked()
            return {"storage_control_mode": "Maximize Self Consumption"}
        controller._fresh_storage_state = fresh
        generation = session.generation
        result = await controller.restore_normal(expected_generation=4 if stale else 5)
        assert result is (not blocked and not stale)
        assert session.generation == generation
        assert session.intent_generation == 5
        assert session.baseline is None
        assert session.owned == {}
        assert hass.services.calls == []
    asyncio.run(scenario())


def test_native_reconciliation_retires_live_remote_baseline_without_replaying_limits():
    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        session = controller._coordinator()
        await controller._load_session(session)
        session.health = "reconciliation_required"
        session.baseline = {
            "storage_control_mode": "Remote Control",
            "storage_command_mode": "Maximize Self Consumption",
            "charge_power_limit": 11400,
            "discharge_power_limit": 11400,
            "command_timeout": 3600,
            "backup_reserve": 10,
            "allow_grid_charge": "Always Allowed",
        }
        session.owned = {"command_timeout": 240, "charge_power_limit": 0}
        session.last_mutation = {
            "operation": "force_discharge", "outcome": "unknown", "intended_value": 5000,
        }
        async def fresh():
            return {
                "storage_control_mode": "Maximize Self Consumption",
                "backup_reserve": 10,
                "allow_grid_charge": "Always Allowed",
            }
        controller._fresh_storage_state = fresh
        result = await controller.reconcile_result()
        assert result["success"]
        assert result["confirmation_source"] == "fresh_native_self_consumption_poll"
        assert session.baseline is None
        assert session.owned == {}
        assert session.store.data["baseline"] is None
        assert hass.services.calls == []
        controller._registry_entry = lambda entity: types.SimpleNamespace(
            platform="solaredge_modbus_multi", device_id="inverter", config_entry_id="upstream"
        )
        # Neither the saved 11,400 W limit nor the ambiguous 5,000 W write
        # becomes a baseline for a later operation.
        assert not await controller.force_charge(15, 2000)
        assert not await controller.force_discharge(15, 2000)
        assert session.baseline is None
        assert hass.services.calls == []
    asyncio.run(scenario())


@pytest.mark.parametrize("old_mode", ["Time of Use", "Backup Only", "unknown"])
def test_native_reconciliation_does_not_retire_unrecognized_baseline_mode(old_mode):
    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        session = controller._coordinator()
        await controller._load_session(session)
        session.health = "reconciliation_required"
        session.baseline = {"storage_control_mode": old_mode}
        async def fresh():
            return {"storage_control_mode": "Maximize Self Consumption"}
        controller._fresh_storage_state = fresh
        result = await controller.reconcile_result()
        assert result["reason"] == "baseline_mismatch"
        assert result["fields"] == ["storage_control_mode"]
        assert not result["success"]
        assert session.baseline == {"storage_control_mode": old_mode}
        assert hass.services.calls == []
    asyncio.run(scenario())


@pytest.mark.parametrize("change_during_poll", [False, True])
def test_reconciliation_keeps_session_bound_to_original_inverter(monkeypatch, change_during_poll):
    async def scenario():
        from power_sync.inverters import solaredge_readback
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        entry = types.SimpleNamespace(inverter="A")
        controller._registry_entry = lambda entity: entry
        controller._physical_identity = lambda current: f"solaredge_modbus_multi:{current.inverter}"
        session = controller._coordinator()
        await controller._load_session(session)
        session.health = "reconciliation_required"
        session.last_mutation = {"operation": "force_discharge", "outcome": "unknown"}
        original = dict(session.last_mutation)
        if not change_during_poll:
            entry.inverter = "B"
        async def readback(hass, entity):
            assert change_during_poll, "Identity mismatch must reject before polling"
            entry.inverter = "B"
            return types.SimpleNamespace(state={"control_mode": "Maximize Self Consumption"}, reason="fresh_upstream_storage_poll", fields=())
        monkeypatch.setattr(solaredge_readback, "async_read_storage_result", readback)
        result = await controller.reconcile_result()
        assert result == {"success": False, "reason": "identity_mismatch", "control_health": "reconciliation_required"}
        assert controller._coordinator() is session
        assert session.identity == "solaredge_modbus_multi:A"
        assert session.last_mutation == original
        assert hass.services.calls == []
    asyncio.run(scenario())
def test_solaredge_self_consumption_selects_and_confirms_native_self_use():
    hass = _SEHass()
    command_state = hass.states.get("select.solaredge_storage_command_mode")
    command_state.attributes["options"] = [
        "Stop",
        "Maximize Self Consumption",
        "Discharge to Minimize Import",
    ]
    hass.states.get("select.solaredge_storage_control_mode").state = "Remote Control"
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")

    assert asyncio.run(controller.connect())
    assert asyncio.run(controller.set_operation_mode("self_consumption"))
    assert command_state.state == "Maximize Self Consumption"
    assert hass.services.calls == [
        (
            "select",
            "select_option",
            {
                "entity_id": "select.solaredge_storage_command_mode",
                "option": "Maximize Self Consumption",
            },
        )
    ]
    assert controller.last_mutation["operation"] == "set_self_consumption"
    assert controller.last_mutation["outcome"] == "confirmed"

    assert asyncio.run(controller.restore_normal())
    assert command_state.state == "Stop"


@pytest.mark.parametrize("marker_persisted", [False, True])
def test_solaredge_curtailment_release_survives_a_reload(marker_persisted):
    """Discord #70: a reload lost the in-memory state and stranded the limit.

    ``solaredge_curtailment_state`` lived only in ``entry_data``. A reload while
    curtailed reset it to "normal", and because the release is level-triggered
    on price the economic branch then logged "already in normal mode" and never
    wrote the active power limit back to 100%. The inverter stayed at 0% until
    a fresh negative-price episode re-entered and left the state machine.
    """
    import ast
    import logging
    from unittest.mock import AsyncMock

    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        await controller._load_session(controller._coordinator())
        direct = types.SimpleNamespace(
            curtail=AsyncMock(return_value=True),
            restore=AsyncMock(return_value=True),
            disconnect=AsyncMock(),
        )
        store = _MemoryStore()
        # The post-reload value: setup always rebuilt entry_data from scratch.
        entry_data = {
            "solaredge_coordinator": controller,
            "solaredge_curtailment_state": "pending" if marker_persisted else "normal",
            "store": store,
        }
        hass.data = {"power_sync": {"entry": entry_data}}
        namespace = {
            "hass": hass,
            "entry": types.SimpleNamespace(
                entry_id="entry", options={"enabled": True}, data={}
            ),
            "DOMAIN": "power_sync",
            "CONF_SOLAREDGE_DC_CURTAILMENT_ENABLED": "enabled",
            "battery_connection_profile": types.SimpleNamespace(
                profile_id="solaredge_composite"
            ),
            "_LOGGER": logging.getLogger(__name__),
            "_get_solaredge_curtailment_controller": lambda _: direct,
            "_direct_dc_curtailment_write_allowed": lambda: True,
            "_solaredge_force_dispatch_active": lambda _: False,
            "export_earnings_are_uneconomic": lambda *_: False,
        }
        source = ROOT / "__init__.py"
        from test_tesla_local_settings import load_function
        namespace["_update_powerwall_store"] = load_function(source, "_update_powerwall_store", {"asyncio": asyncio})
        setup = next(
            n
            for n in ast.parse(source.read_text()).body
            if getattr(n, "name", None) == "async_setup_entry"
        )
        for name in (
            "_persist_solaredge_curtailment_marker",
            "_solaredge_curtailment_write",
            "handle_solaredge_curtailment",
        ):
            node = next(n for n in setup.body if getattr(n, "name", None) == name)
            exec(
                compile(ast.Module(body=[node], type_ignores=[]), str(source), "exec"),
                namespace,
            )

        # Export is economic (+3.9c/kWh earnings), so the limit must be released.
        await namespace["handle_solaredge_curtailment"](feedin_price=-3.9, import_price=20.4)

        if marker_persisted:
            direct.restore.assert_awaited_once()
            assert entry_data["solaredge_curtailment_state"] == "normal"
            assert "solaredge_curtailment_owned" not in (store.data or {})
        else:
            direct.restore.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize("limit", [0, 100, None])
def test_solaredge_curtailment_records_ownership_across_a_restart(limit):
    """A curtail must leave a marker so the next process can still release it."""
    import ast
    import logging
    from unittest.mock import AsyncMock

    async def scenario():
        hass = _SEHass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        await controller._load_session(controller._coordinator())
        direct = types.SimpleNamespace(
            curtail=AsyncMock(return_value=True),
            restore=AsyncMock(return_value=True),
            disconnect=AsyncMock(),
            read_active_power_limit=AsyncMock(return_value=limit),
        )
        store = _MemoryStore()
        entry_data = {
            "solaredge_coordinator": controller,
            "solaredge_curtailment_state": "normal",
            "store": store,
        }
        hass.data = {"power_sync": {"entry": entry_data}}
        namespace = {
            "hass": hass,
            "entry": types.SimpleNamespace(
                entry_id="entry", options={"enabled": True}, data={}
            ),
            "DOMAIN": "power_sync",
            "CONF_SOLAREDGE_DC_CURTAILMENT_ENABLED": "enabled",
            "battery_connection_profile": types.SimpleNamespace(
                profile_id="solaredge_composite"
            ),
            "_LOGGER": logging.getLogger(__name__),
            "async_dispatcher_send": lambda *_: None,
            "_get_solaredge_curtailment_controller": lambda _: direct,
            "_direct_dc_curtailment_write_allowed": lambda: True,
            "_solaredge_force_dispatch_active": lambda _: False,
            "export_earnings_are_uneconomic": lambda *_: True,
            "math": __import__("math"),
        }
        source = ROOT / "__init__.py"
        from test_tesla_local_settings import load_function
        namespace["_update_powerwall_store"] = load_function(source, "_update_powerwall_store", {"asyncio": asyncio})
        setup = next(
            n
            for n in ast.parse(source.read_text()).body
            if getattr(n, "name", None) == "async_setup_entry"
        )
        for name in (
            "_persist_solaredge_curtailment_marker",
            "_solaredge_curtailment_write",
            "handle_solaredge_curtailment",
        ):
            node = next(n for n in setup.body if getattr(n, "name", None) == name)
            exec(
                compile(ast.Module(body=[node], type_ignores=[]), str(source), "exec"),
                namespace,
            )

        await namespace["handle_solaredge_curtailment"](feedin_price=10.0, import_price=-1.0)
        direct.curtail.assert_awaited_once()
        assert entry_data["solaredge_curtailment_state"] == "curtailed"
        assert store.data["solaredge_curtailment_owned"] is True

        # The restarted process verifies the old owned limit before deciding
        # whether to reapply it; unavailable readback must remain pending.
        entry_data["solaredge_curtailment_state"] = "pending"
        await namespace["handle_solaredge_curtailment"](feedin_price=10.0, import_price=-1.0)
        assert direct.curtail.await_count == (2 if limit == 100 else 1)
        assert entry_data["solaredge_curtailment_state"] == (
            "pending" if limit is None else "curtailed"
        )
        assert store.data["solaredge_curtailment_owned"] is True

    asyncio.run(scenario())


def _se_reporter_hass():
    """Model the SolarEdge site from Discord #70: permanent Remote Control."""
    hass = _SEHass()
    hass.states.get("select.solaredge_storage_control_mode").state = "Remote Control"
    command = hass.states.get("select.solaredge_storage_command_mode")
    command.attributes["options"] = [
        "Stop",
        "Charge from Solar Power and Grid",
        "Charge from Solar Power",
        "Discharge to Maximize Export",
        "Maximize Self Consumption",
        "Solar Power Only (Off)",
    ]
    command.state = "Maximize Self Consumption"
    for key in ("charge", "discharge"):
        limit = hass.states.get(f"number.solaredge_storage_{key}_limit")
        limit.state = "11400"
        limit.attributes["max"] = 11400
    hass.states.get("number.solaredge_storage_command_timeout").state = "3600"
    return hass


def _se_restart(hass, controller):
    """Replay the persisted journal in a fresh controller, as HA does on start."""
    store = controller._coordinator().store
    hass._powersync_solaredge_controls.clear()
    restarted = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    restarted._create_store = lambda identity: store
    return restarted


def _se_observed(controller):
    """Decode the registers the way a fresh upstream storage read would."""

    async def fresh():
        snapshot = {"storage_default_mode": "Maximize Self Consumption"}
        for key, entity in controller._control_entity_map.items():
            state = controller.hass.states.get(entity)
            if state is not None:
                snapshot[key] = state.state
        return snapshot

    return fresh


def test_solaredge_supervised_release_restores_a_contained_dispatch():
    """Discord #70: a clean restart mid-dispatch stranded the battery for good.

    The dispatch completed and was confirmed, but the outstanding ownership
    record contained control on the next start, and containment refused the
    restore, every other write and the supervised service alike — leaving the
    discharge limit at 0 W with no software path back.
    """

    async def scenario():
        hass = _se_reporter_hass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        assert await controller.force_charge(30, 5000)
        assert hass.states.get("number.solaredge_storage_discharge_limit").state == "0.0"
        assert (
            hass.states.get("select.solaredge_storage_control_mode").state
            == "Remote Control"
        )

        restarted = _se_restart(hass, controller)
        assert await restarted.connect()
        assert restarted.control_health == "reconciliation_required"

        # Containment still refuses a new dispatch before reconciliation.
        writes = len(hass.services.calls)
        assert not await restarted.force_discharge(15, 2000)
        assert len(hass.services.calls) == writes

        restarted._fresh_storage_state = _se_observed(restarted)
        result = await restarted.reconcile_result()
        assert result == {
            "success": True,
            "control_health": "ready",
            "reason": "reconciled",
            "confirmation_source": "released_owned_dispatch",
        }
        assert (
            restarted._coordinator().last_reconciliation["reason"]
            == "released_owned_dispatch"
        )
        assert restarted._coordinator().owned == {}
        assert restarted._saved_control_state is None
        states = hass.states
        assert states.get("number.solaredge_storage_discharge_limit").state == "11400.0"
        assert states.get("number.solaredge_storage_charge_limit").state == "11400.0"
        assert states.get("number.solaredge_storage_command_timeout").state == "3600.0"
        assert states.get("switch.solaredge_allow_grid_charge").state == "off"
        assert (
            states.get("select.solaredge_storage_command_mode").state
            == "Maximize Self Consumption"
        )
        # The reporter's own permanent setting is never written.
        assert states.get("select.solaredge_storage_control_mode").state == "Remote Control"
        # Control is usable again without a power cycle.
        assert await restarted.force_discharge(15, 2000)

    asyncio.run(scenario())


def test_solaredge_supervised_release_after_the_command_lease_expires():
    """The inverter reverts the command mode itself; the limits stay where PowerSync left them."""

    async def scenario():
        hass = _se_reporter_hass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        assert await controller.force_charge(30, 5000)
        restarted = _se_restart(hass, controller)
        assert await restarted.connect()

        # SolarEdge's command-timeout lease expires: the command mode returns to
        # the default while charge/discharge limits do not.
        hass.states.get("select.solaredge_storage_command_mode").state = (
            "Maximize Self Consumption"
        )
        restarted._fresh_storage_state = _se_observed(restarted)
        result = await restarted.reconcile_result()
        assert result["success"] is True
        assert result["confirmation_source"] == "released_owned_dispatch"
        assert restarted.control_health == "ready"
        assert (
            hass.states.get("number.solaredge_storage_discharge_limit").state
            == "11400.0"
        )
        assert (
            hass.states.get("number.solaredge_storage_charge_limit").state == "11400.0"
        )

    asyncio.run(scenario())


def test_solaredge_supervised_release_recovers_reserve_only_ownership():
    """A single reserve write is enough to contain control across a restart."""

    async def scenario():
        hass = _se_reporter_hass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        assert await controller.set_backup_reserve(25)
        restarted = _se_restart(hass, controller)
        assert await restarted.connect()
        assert restarted.control_health == "reconciliation_required"

        restarted._fresh_storage_state = _se_observed(restarted)
        assert (await restarted.reconcile_result())["success"] is True
        assert restarted.control_health == "ready"
        assert hass.states.get("number.solaredge_backup_reserve").state == "15.0"

    asyncio.run(scenario())


def test_solaredge_supervised_release_refuses_an_uncertain_write():
    """A possibly-transmitted write is still contained; only confirmed work is released."""

    async def scenario():
        hass = _se_reporter_hass()
        hass.services = _SEFailingServices(
            hass.states, "select.solaredge_storage_command_mode"
        )
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        assert not await controller.force_charge(30, 5000)
        assert controller._coordinator().last_mutation["outcome"] == "unknown"

        restarted = _se_restart(hass, controller)
        assert await restarted.connect()
        assert restarted.control_health == "reconciliation_required"
        restarted._fresh_storage_state = _se_observed(restarted)
        writes = len(hass.services.calls)
        result = await restarted.reconcile_result()
        assert result["success"] is False
        assert result["reason"] == "baseline_mismatch"
        assert len(hass.services.calls) == writes
        assert restarted.control_health == "reconciliation_required"

    asyncio.run(scenario())


def test_solaredge_supervised_release_refuses_an_externally_changed_field():
    """Anything PowerSync did not write still requires supervised reconciliation."""

    async def scenario():
        hass = _se_reporter_hass()
        controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
        assert await controller.force_charge(30, 5000)
        restarted = _se_restart(hass, controller)
        assert await restarted.connect()

        hass.states.get("select.solaredge_storage_command_mode").state = (
            "Maximize Self Consumption"
        )
        # Neither PowerSync's value nor the baseline it captured.
        hass.states.get("number.solaredge_storage_discharge_limit").state = "7000"
        restarted._fresh_storage_state = _se_observed(restarted)
        writes = len(hass.services.calls)
        result = await restarted.reconcile_result()
        assert result["success"] is False
        assert result["reason"] == "baseline_mismatch"
        assert "discharge_power_limit" in result["fields"]
        assert len(hass.services.calls) == writes
        assert restarted.control_health == "reconciliation_required"

    asyncio.run(scenario())


def test_solaredge_load_following_targets_require_usable_current_site_data():
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    valid = {"telemetry_ready": True, "last_update": now,
             "load_power": .93, "battery_power": -.5}
    target = SolarEdgeController.load_following_target_w
    assert target(valid) == pytest.approx(1430)
    assert target({**valid, "battery_power": .5}) == pytest.approx(930)
    assert target({**valid, "load_power": 0, "battery_power": 0}) == 0
    invalid = [
        {}, {**valid, "telemetry_ready": False},
        {**valid, "last_update": now - timedelta(seconds=121)},
        {**valid, "last_update": now + timedelta(seconds=10)},
        {**valid, "last_update": None},
        {**valid, "load_power": -1}, {**valid, "load_power": float("inf")},
        {**valid, "battery_power": None}, {**valid, "battery_power": float("nan")},
    ]
    for data in invalid:
        assert target(data) is None


@pytest.mark.parametrize("source", ["battery_level", "battery_power", "inverter_dc_power", "grid_power", "load_power"])
@pytest.mark.parametrize("age", [121, -10, None])
def test_solaredge_bridge_rejects_stale_source_even_when_reread_now(source, age):
    """Ticket #108 recurrence: a new bridge read is not new inverter data."""
    hass = _SEHass()
    for suffix, value in (("m1_ac_power", "1810"), ("load_power", "483")):
        entity_id = f"sensor.solaredge_{suffix}"
        hass.states._states[entity_id] = _SEState(entity_id, value, {"unit_of_measurement": "W"})
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    assert asyncio.run(controller.connect())
    entity = hass.states.get(controller._entity_map[source])
    stamp = datetime.now(timezone.utc) - timedelta(seconds=age) if age is not None else None
    entity.last_reported = stamp
    entity.last_updated = stamp
    for _ in range(2):
        status = controller.get_status()
        assert status["telemetry_ready"] is False
        assert status["last_update"] == (stamp if age == 121 else None)
        assert SolarEdgeController.load_following_target_w(status) is None
    entity.last_reported = datetime.now(timezone.utc)
    assert controller.get_status()["telemetry_ready"] is True
    assert hass.services.calls == []


def test_solaredge_bridge_accepts_unchanged_recently_reported_values():
    hass = _SEHass()
    now = datetime.now(timezone.utc)
    for state in hass.states.async_all():
        state.last_updated = now - timedelta(hours=4)
        state.last_reported = now
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    status = controller.get_status()
    assert status["telemetry_ready"] is True
    assert status["last_update"] == now


def test_solaredge_bridge_ignores_unused_stale_sources_and_uses_last_updated_fallback():
    hass = _SEHass()
    for entity_id in ("sensor.other_solaredge_b1_state_of_energy", "sensor.solaredge_i1_ac_power"):
        hass.states._states[entity_id] = _SEState(entity_id, "2300", {"unit_of_measurement": "W"})
        hass.states.get(entity_id).last_reported -= timedelta(hours=4)
    controller = SolarEdgeEnergyController(hass, entity_prefix="solaredge")
    state = hass.states.get("sensor.solaredge_b1_dc_power")
    del state.last_reported
    assert controller.telemetry_ready()
    state.last_updated -= timedelta(minutes=3)
    assert not controller.telemetry_ready()
    assert hass.services.calls == []


# ---------------------------------------------------------------------------
# Leader/follower sites: every configured unit receives the same limit.
# ---------------------------------------------------------------------------

from power_sync.inverters.solaredge import (  # noqa: E402
    format_follower_unit_ids,
    parse_follower_unit_ids,
)


class _UnitResult:
    def __init__(self, registers=None, error=False):
        self.registers = registers or []
        self._error = error

    def isError(self):
        return self._error


def _telemetry_registers(ac_w, status=4):
    regs = [0] * 38
    regs[12] = ac_w
    regs[29] = ac_w
    regs[36] = status
    return regs


class _MultiUnitClient:
    """pymodbus 3.10+ style client addressing units with ``device_id``."""

    def __init__(self, limits, *, reject=(), raise_on=(), no_response=(),
                 sticky=(), telemetry=None):
        self.connected = True
        self.limits = dict(limits)
        self.reject = set(reject)
        self.raise_on = set(raise_on)
        self.no_response = set(no_response)
        self.sticky = set(sticky)
        self.telemetry = telemetry or {}
        self.writes = []

    async def write_register(self, address, value, *, device_id=1, no_response_expected=False):
        self.writes.append((device_id, value))
        assert address == SolarEdgeController.REG_ACTIVE_POWER_LIMIT
        if device_id in self.raise_on:
            raise OSError("connection reset mid-write")
        if device_id in self.no_response:
            return None
        if device_id in self.reject:
            return _UnitResult(error=True)
        if device_id not in self.sticky:
            self.limits[device_id] = value
        return _UnitResult()

    async def read_holding_registers(self, address, *, count=1, device_id=1, no_response_expected=False):
        if address == SolarEdgeController.REG_ACTIVE_POWER_LIMIT:
            value = self.limits.get(device_id)
            return _UnitResult([value]) if value is not None else _UnitResult(error=True)
        if address == SolarEdgeController.REG_INVERTER_DATA and device_id in self.telemetry:
            return _UnitResult(self.telemetry[device_id])
        return _UnitResult(error=True)

    def close(self):
        self.connected = False


def _leader_follower(client, followers="2", rated=15000):
    controller = SolarEdgeController(host="inverter", rated_power_w=rated, follower_unit_ids=followers)
    controller._client = client
    controller._connected = True
    return controller


@pytest.mark.parametrize(
    "value, expected",
    [
        (None, ()), ("", ()), ("  ", ()), ("2", (2,)), ("2, 3", (2, 3)),
        ("3 2;3", (3, 2)), ([2, 3, 2], (2, 3)), ((4.0,), (4,)),
    ],
)
def test_solaredge_follower_unit_ids_parse(value, expected):
    assert parse_follower_unit_ids(value, primary_unit_id=1) == expected


@pytest.mark.parametrize(
    "value",
    ["0", "248", "two", "2.5", "-2", "1", "2,1", [True], 7, list(range(2, 34)), "²"],
)
def test_solaredge_follower_unit_ids_reject_malformed_entries(value):
    with pytest.raises(ValueError):
        parse_follower_unit_ids(value, primary_unit_id=1)


def test_solaredge_follower_unit_ids_canonical_text():
    assert format_follower_unit_ids(" 3,2 ,3") == "3, 2"
    assert format_follower_unit_ids("") == ""


def test_solaredge_invalid_or_duplicate_stored_followers_keep_single_unit_control():
    assert SolarEdgeController(host="x", follower_unit_ids="2,x").unit_ids == (1,)
    assert SolarEdgeController(host="x", slave_id=2, follower_unit_ids="2, 3").unit_ids == (2, 3)
    assert SolarEdgeController(host="x").unit_ids == (1,)


def test_solaredge_followers_curtail_and_restore_with_the_combined_rating():
    client = _MultiUnitClient({1: 100, 2: 100})
    controller = _leader_follower(client)

    # 3 kW of house load from a 5 kW leader plus a 10 kW follower is 20%.
    assert asyncio.run(controller.curtail(home_load_w=3000))
    assert client.writes == [(1, 20), (2, 20)]
    assert asyncio.run(controller.read_active_power_limit()) == 20

    assert asyncio.run(controller.curtail())
    assert client.writes[-2:] == [(1, 0), (2, 0)]
    assert client.limits == {1: 0, 2: 0}

    assert asyncio.run(controller.restore())
    assert client.writes[-2:] == [(1, 100), (2, 100)]
    assert client.limits == {1: 100, 2: 100}


def test_solaredge_restore_requires_every_unit_to_read_back_full_output(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    client = _MultiUnitClient({1: 0, 2: 0}, sticky={2})
    controller = _leader_follower(client)

    assert not asyncio.run(controller.restore())
    # The leader is still released; the follower's 0% keeps restore pending.
    assert client.writes == [(1, 100), (2, 100)]
    assert client.limits == {1: 100, 2: 0}
    assert asyncio.run(controller.read_active_power_limit()) is None


@pytest.mark.parametrize(
    "client_kwargs, determinate",
    [
        ({"reject": {2}}, False),          # leader changed, follower refused
        ({"raise_on": {2}}, False),        # follower outcome unknown
        ({"no_response": {1}, "reject": {2}}, False),
        ({"reject": {1, 2}}, True),        # both units positively unchanged
        ({"reject": {1}}, False),          # follower changed after leader refused
    ],
)
def test_solaredge_partial_follower_write_is_never_success_or_determinate(client_kwargs, determinate):
    client = _MultiUnitClient({1: 100, 2: 100}, **client_kwargs)
    controller = _leader_follower(client)

    assert not asyncio.run(controller._set_active_power_limit(0))
    # Every unit is attempted, so a failure on one never skips the others.
    assert [unit for unit, _ in client.writes] == [1, 2]
    assert controller.last_limit_write_was_determinate() is determinate


def test_solaredge_follower_is_never_written_without_a_unit_keyword():
    class _LegacyClient:
        connected = True

        def __init__(self):
            self.writes = []

        async def write_register(self, address, value):
            self.writes.append(value)
            return _UnitResult()

    client = _LegacyClient()
    controller = _leader_follower(client)
    assert not asyncio.run(controller._set_active_power_limit(0))
    # Checked before anything is sent: no partial limit, and a clean refusal.
    assert client.writes == []
    assert controller.last_limit_write_was_determinate() is True

    # A full release still releases the main unit; the follower can never be
    # reached through the main unit's unaddressed write.
    assert not asyncio.run(controller._set_active_power_limit(100))
    assert client.writes == [100]
    assert controller.last_limit_write_was_determinate() is False


def test_solaredge_single_unit_write_keeps_the_existing_request_shape():
    client = _MultiUnitClient({1: 100})
    controller = _leader_follower(client, followers="")
    assert asyncio.run(controller.curtail(home_load_w=3000))
    assert client.writes == [(1, 20)]


def _entity_hass(entities, *, stale=()):
    now = datetime.now(timezone.utc)
    states = {
        entity: types.SimpleNamespace(state=str(value), last_reported=now - timedelta(minutes=10))
        for entity, value in entities.items()
    }
    calls = []

    async def async_call(domain, service, data, blocking=False):
        calls.append((domain, service, data))
        if domain == "number":
            states[data["entity_id"]].state = str(data["value"])
        if domain == "homeassistant":
            ids = data["entity_id"] if isinstance(data["entity_id"], list) else [data["entity_id"]]
            for entity in ids:
                if entity not in stale:
                    states[entity].last_reported = datetime.now(timezone.utc)

    hass = types.SimpleNamespace(
        states=types.SimpleNamespace(get=states.get),
        services=types.SimpleNamespace(async_call=async_call),
    )
    return hass, calls


@pytest.mark.parametrize("entity_prefix", ["solaredge", "solaredge_i1", ""])
def test_solaredge_entity_fallback_writes_each_follower_by_unit_entity(entity_prefix):
    hass, calls = _entity_hass({
        "number.solaredge_i1_active_power_limit": 100,
        "number.solaredge_i2_active_power_limit": 100,
    })
    controller = SolarEdgeController(
        host="", rated_power_w=15000, entity_prefix=entity_prefix,
        hass=hass, follower_unit_ids="2",
    )
    assert asyncio.run(controller.connect())
    assert asyncio.run(controller.curtail(home_load_w=3000))
    assert calls == [
        ("number", "set_value", {"entity_id": "number.solaredge_i1_active_power_limit", "value": 20}),
        ("number", "set_value", {"entity_id": "number.solaredge_i2_active_power_limit", "value": 20}),
    ]


def test_solaredge_entity_fallback_missing_follower_refuses_limit_but_allows_release():
    hass, calls = _entity_hass({"number.solaredge_i1_active_power_limit": 100})
    controller = SolarEdgeController(host="", entity_prefix="solaredge", hass=hass, follower_unit_ids="2")
    assert asyncio.run(controller.connect())
    assert not asyncio.run(controller.curtail())
    assert calls == []  # never a leader-only curtailment
    assert controller.last_limit_write_was_determinate() is True

    assert not asyncio.run(controller._set_active_power_limit(100))
    assert calls == [
        ("number", "set_value", {"entity_id": "number.solaredge_i1_active_power_limit", "value": 100}),
    ]
    assert controller.last_limit_write_was_determinate() is False


@pytest.mark.parametrize(
    "entities, followers, expected",
    [
        # Main unit 2: resolved by its own ID, never by the i1 default.
        ({"number.solaredge_i1_active_power_limit": 100, "number.solaredge_i2_active_power_limit": 100},
         "1", ["number.solaredge_i2_active_power_limit", "number.solaredge_i1_active_power_limit"]),
        ({"number.solaredge_i1_active_power_limit": 100, "number.solaredge_i2_active_power_limit": 100,
          "number.solaredge_i3_active_power_limit": 100},
         "3", ["number.solaredge_i2_active_power_limit", "number.solaredge_i3_active_power_limit"]),
        # Main unit 2 without its own entity: refused, not written to i1.
        ({"number.solaredge_i1_active_power_limit": 100, "number.solaredge_i3_active_power_limit": 100},
         "3", []),
    ],
)
def test_solaredge_entity_fallback_resolves_main_unit_by_its_own_id(entities, followers, expected):
    hass, calls = _entity_hass(entities)
    controller = SolarEdgeController(host="", slave_id=2, hass=hass, follower_unit_ids=followers)
    controller._connected = True
    controller._use_entity_mode = True
    assert asyncio.run(controller.curtail()) is bool(expected)
    assert [data["entity_id"] for _, _, data in calls] == expected


def test_solaredge_malformed_stored_followers_refuse_limits_but_release_main_unit():
    client = _MultiUnitClient({1: 0, 2: 0})
    controller = _leader_follower(client, followers="2,x")
    assert controller.unit_ids == (1,)
    assert not asyncio.run(controller.curtail(home_load_w=3000))
    assert client.writes == []
    assert controller.last_limit_write_was_determinate() is True
    assert asyncio.run(controller._set_active_power_limit(100))
    assert client.writes == [(1, 100)]


def test_solaredge_permission_is_rechecked_before_each_unit():
    client = _MultiUnitClient({1: 100, 2: 100})
    controller = _leader_follower(client)
    checks = iter([True, False])
    assert not asyncio.run(controller._set_unit_limits({1: 0, 2: 0}, allowed=lambda: next(checks)))
    assert client.writes == [(1, 0)]
    assert controller.last_limit_write_was_determinate() is False


@pytest.mark.parametrize("limits, mixed", [({1: 0, 2: 100}, True), ({1: 0}, False), ({1: 0, 2: 0}, False)])
def test_solaredge_mixed_readback_is_distinct_from_unavailable(limits, mixed):
    controller = _leader_follower(_MultiUnitClient(limits))
    asyncio.run(controller.read_active_power_limit())
    assert controller.last_limit_readback_was_mixed() is mixed


@pytest.mark.parametrize("stale, expected", [((), 0), (("number.solaredge_i2_active_power_limit",), None)])
def test_solaredge_entity_readback_refreshes_and_requires_every_unit(stale, expected):
    hass, calls = _entity_hass(
        {"number.solaredge_i1_active_power_limit": 0, "number.solaredge_i2_active_power_limit": 0},
        stale=stale,
    )
    controller = SolarEdgeController(host="", entity_prefix="solaredge", hass=hass, follower_unit_ids="2")
    assert asyncio.run(controller.connect())
    assert asyncio.run(controller.read_active_power_limit()) == expected
    assert calls[0] == (
        "homeassistant", "update_entity",
        {"entity_id": ["number.solaredge_i1_active_power_limit", "number.solaredge_i2_active_power_limit"]},
    )


@pytest.mark.parametrize("limits, expected", [({1: 0, 2: 100}, None), ({1: 40, 2: 40}, 40), ({1: 0}, None)])
def test_solaredge_follower_readback_needs_one_shared_valid_limit(limits, expected):
    controller = _leader_follower(_MultiUnitClient(limits))
    assert asyncio.run(controller.read_active_power_limit()) == expected


def test_solaredge_status_reports_site_output_and_any_curtailed_unit():
    client = _MultiUnitClient(
        {1: 100, 2: 40},
        telemetry={1: _telemetry_registers(4000), 2: _telemetry_registers(8000, status=5)},
    )
    controller = _leader_follower(client)
    state = asyncio.run(controller.get_status())
    assert state.power_output_w == 12000
    assert state.is_curtailed is True
    assert state.power_limit_percent == 40
    assert state.attributes["unit_active_power_limits"] == {"1": 100, "2": 40}
    assert state.attributes["ac_power_w"] == 4000  # raw attributes stay the main unit's
    assert [unit["unit_id"] for unit in state.attributes["unit_telemetry"]] == [1, 2]

    # A follower without telemetry withholds the site total rather than under-reporting.
    del client.telemetry[2]
    client.limits[2] = 100
    state = asyncio.run(controller.get_status())
    assert state.power_output_w is None
    assert state.is_curtailed is False
    assert state.power_limit_percent == 100
