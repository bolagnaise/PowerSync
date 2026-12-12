"""Tests for the Solplanet Home Assistant battery bridge."""

from __future__ import annotations

import asyncio
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
COMPONENT_ROOT = ROOT / "custom_components" / "power_sync"


def _install_stubs() -> None:
    ha_root = types.ModuleType("homeassistant")
    ha_helpers = types.ModuleType("homeassistant.helpers")
    ha_entity_registry = types.ModuleType("homeassistant.helpers.entity_registry")
    ha_util = types.ModuleType("homeassistant.util")
    ha_dt = types.ModuleType("homeassistant.util.dt")

    ha_entity_registry.async_get = lambda hass: hass.entity_registry
    ha_entity_registry.async_entries_for_config_entry = (
        lambda registry, entry_id: registry.entries_for(entry_id)
    )
    ha_dt.now = lambda: datetime(2026, 11, 19, 14, 52)
    ha_dt.utcnow = lambda: datetime(2026, 11, 19, 14, 52, tzinfo=timezone.utc)

    ha_helpers.entity_registry = ha_entity_registry
    ha_util.dt = ha_dt
    ha_root.helpers = ha_helpers
    ha_root.util = ha_util

    sys.modules["homeassistant"] = ha_root
    sys.modules["homeassistant.helpers"] = ha_helpers
    sys.modules["homeassistant.helpers.entity_registry"] = ha_entity_registry
    sys.modules["homeassistant.util"] = ha_util
    sys.modules["homeassistant.util.dt"] = ha_dt

    power_sync = types.ModuleType("power_sync")
    power_sync.__path__ = [str(COMPONENT_ROOT)]
    sys.modules["power_sync"] = power_sync
    inverters = types.ModuleType("power_sync.inverters")
    inverters.__path__ = [str(COMPONENT_ROOT / "inverters")]
    sys.modules["power_sync.inverters"] = inverters


_install_stubs()

from power_sync.inverters.solplanet import SolplanetBatteryController
from power_sync.inverters.solplanet_slots import solplanet_slot_end
from power_sync.inverters.solplanet_feedback import ExportSample


class _FakeState:
    def __init__(
        self,
        entity_id: str,
        state: str,
        *,
        options: list[str] | None = None,
        unit: str = "W",
    ):
        self.entity_id = entity_id
        self.state = state
        self.last_reported = datetime(2026, 11, 19, 14, 52, tzinfo=timezone.utc)
        self.attributes = {"unit_of_measurement": unit}
        if options is not None:
            self.attributes["options"] = options


class _FakeStates:
    def __init__(self, states: list[_FakeState]):
        self._states = {state.entity_id: state for state in states}

    def get(self, entity_id: str | None):
        return self._states.get(entity_id or "")

    def set(self, entity_id: str, state: str) -> None:
        old = self._states.get(entity_id)
        self._states[entity_id] = _FakeState(
            entity_id,
            state,
            options=old.attributes.get("options") if old else None,
        )


class _FakeRegistry:
    def __init__(self, entity_ids: list[str]):
        self._entries = [
            SimpleNamespace(
                entity_id=entity_id,
                unique_id=entity_id.split(".", 1)[1],
                domain=entity_id.split(".", 1)[0],
                platform="solplanet",
            )
            for entity_id in entity_ids
        ]

    def entries_for(self, entry_id: str):
        assert entry_id == "solplanet-entry"
        return self._entries


class _FakeServices:
    def __init__(
        self,
        states: _FakeStates,
        *,
        replace_schedule: bool = True,
        clear_schedule: bool = True,
    ):
        self.states = states
        self.replace_schedule = replace_schedule
        self.clear_schedule = clear_schedule
        self.calls: list[tuple[str, str, dict]] = []

    def has_service(self, domain: str, service: str) -> bool:
        return domain == "solplanet" and (
            (service == "replace_schedule_day" and self.replace_schedule)
            or (service == "clear_schedule" and self.clear_schedule)
        )

    async def async_call(
        self,
        domain: str,
        service: str,
        data: dict,
        blocking: bool = True,
    ):
        self.calls.append((domain, service, dict(data)))
        if domain == "select" and service == "select_option":
            self.states.set(data["entity_id"], data["option"])
        elif domain == "number" and service == "set_value":
            self.states.set(data["entity_id"], str(data["value"]))
        elif domain == "solplanet" and service == "replace_schedule_day":
            state = self.states.get(data["entity_id"])
            raw_schedule = state.attributes["raw_schedule"]
            raw_schedule[data["day"]] = [
                0x3C02
                + (slot["start_hour"] * 0x1000000)
                + ((slot["start_minute"] // 30) * 0x1E0000)
                + ((slot["duration"] - 1) * 0x3C00)
                + (1 if slot["mode"] == "discharge" else 0)
                for slot in data["slots"]
            ]
            if "pin" in data:
                state.attributes["pin"] = data["pin"]
            if "pout" in data:
                state.attributes["pout"] = data["pout"]
        elif domain == "solplanet" and service == "clear_schedule":
            state = self.states.get(data["entity_id"])
            for day in state.attributes["raw_schedule"]:
                state.attributes["raw_schedule"][day] = []


class _FakeHass:
    def __init__(self):
        states = [
            _FakeState("sensor.eq1_inverter_power", "2000"),
            _FakeState("sensor.battery_eq1_battery_power", "-2000"),
            _FakeState("sensor.battery_eq1_battery_state_of_charge", "72"),
            _FakeState("sensor.battery_eq1_battery_state_of_health", "96"),
            _FakeState("sensor.battery_eq1_pv_power", "4000"),
            _FakeState("sensor.eastron_meter_power", "500"),
            _FakeState(
                "select.battery_eq1_work_mode",
                "Self-consumption mode",
                options=[
                    "Self-consumption mode",
                    "Reserve power mode",
                    "Time of use mode",
                    "Custom mode",
                ],
            ),
            _FakeState("number.battery_eq1_schedule_input_power", "0"),
            _FakeState("number.battery_eq1_schedule_output_power", "0"),
            _FakeState("binary_sensor.battery_eq1_schedule_configured", "off"),
        ]
        self.states = _FakeStates(states)
        schedule_state = self.states.get(
            "binary_sensor.battery_eq1_schedule_configured"
        )
        schedule_state.attributes.update(
            {
                "raw_schedule": {
                    day: []
                    for day in ("Mon", "Tus", "Wen", "Thu", "Fri", "Sat", "Sun")
                },
                "pin": 0,
                "pout": 0,
            }
        )
        self.services = _FakeServices(self.states)
        self.entity_registry = _FakeRegistry([state.entity_id for state in states])
        for entry in self.entity_registry._entries:
            if entry.entity_id == "sensor.eq1_inverter_power":
                entry.unique_id = "solplanet_eq1_pac"
            elif entry.entity_id == "sensor.battery_eq1_battery_power":
                entry.unique_id = "solplanet_battery_eq1_pb"


def _controller(
    hass: _FakeHass,
    *,
    inverter_ac_limit_kw: float = 10.0,
) -> SolplanetBatteryController:
    return SolplanetBatteryController(
        hass,
        "solplanet-entry",
        battery_capacity_kwh=51.2,
        max_charge_kw=5,
        max_discharge_kw=10,
        inverter_ac_limit_kw=inverter_ac_limit_kw,
    )


def test_connect_discovers_control_entities():
    hass = _FakeHass()
    controller = _controller(hass)

    assert asyncio.run(controller.connect())
    assert set(controller._entity_map) == {
        "work_mode", "schedule_input_power", "schedule_output_power",
        "schedule_configured",
    }


def test_force_charge_caps_requested_power_at_configured_maximum():
    hass = _FakeHass()
    controller = _controller(hass)

    assert asyncio.run(controller.force_charge(30, 6000))

    calls = hass.services.calls
    assert calls[0][0:2] == ("solplanet", "replace_schedule_day")
    assert calls[0][2] == {
        "entity_id": "binary_sensor.battery_eq1_schedule_configured",
        "day": "Thu",
        "slots": [
            {
                "start_hour": 14,
                "start_minute": 30,
                "duration": 1,
                "mode": "charge",
            }
        ],
        "pin": 5000,
        "pout": 10000,
    }
    assert type(calls[0][2]["pin"]) is int
    assert calls[1][0:2] == ("select", "select_option")
    assert calls[1][2]["option"] == "Custom mode"


def test_force_charge_uses_requested_power_below_configured_maximum():
    hass = _FakeHass()
    controller = _controller(hass)

    assert asyncio.run(controller.force_charge(30, 3000))

    schedule_call = hass.services.calls[0]
    assert schedule_call[2]["pin"] == 3000
    assert type(schedule_call[2]["pin"]) is int
    assert schedule_call[2]["pout"] == 10000


@pytest.mark.parametrize("power_w", [-1, float("nan"), float("inf")])
def test_force_charge_rejects_invalid_requested_power(power_w):
    hass = _FakeHass()
    controller = _controller(hass)

    with pytest.raises(ValueError, match="finite nonnegative"):
        asyncio.run(controller.force_charge(30, power_w))

    assert hass.services.calls == []


def test_restore_clears_all_schedule_days_and_returns_to_self_consumption():
    hass = _FakeHass()
    controller = _controller(hass)

    assert asyncio.run(controller.force_discharge(60, 8000))
    hass.services.calls.clear()
    assert asyncio.run(controller.restore_normal())

    assert hass.services.calls[0][0:2] == ("solplanet", "clear_schedule")
    assert hass.services.calls[0][2] == {
        "entity_id": "binary_sensor.battery_eq1_schedule_configured",
        "day": "all",
    }
    assert hass.services.calls[1][0:2] == ("select", "select_option")
    assert hass.services.calls[1][2]["option"] == "Self-consumption mode"


def test_restore_clears_schedule_when_persisted_force_ownership_is_recovered():
    hass = _FakeHass()
    controller = _controller(hass)

    assert asyncio.run(controller.restore_normal(clear_owned_schedule=True))

    assert hass.services.calls[0][0:2] == ("solplanet", "clear_schedule")
    assert hass.services.calls[0][2]["day"] == "all"
    assert hass.services.calls[1][2]["option"] == "Self-consumption mode"


def test_dispatch_that_would_cross_midnight_fails_without_writing():
    hass = _FakeHass()
    controller = _controller(hass)
    controller._current_slot_start = lambda: (3, 22, 30)

    assert asyncio.run(controller.force_charge(120, 3000)) is False
    assert hass.services.calls == []


def test_last_half_hour_schedules_from_2300_without_crossing_midnight(monkeypatch):
    import power_sync.inverters.solplanet as solplanet

    monkeypatch.setattr(solplanet.dt_util, "now", lambda: datetime(2026, 11, 19, 23, 40))
    hass = _FakeHass()
    controller = _controller(hass)

    assert controller._current_slot_start() == (3, 23, 0)
    assert asyncio.run(controller.force_charge(5, 3000)) is True
    assert hass.services.calls[0][2]["slots"][0]["start_hour"] == 23
    assert hass.services.calls[0][2]["slots"][0]["start_minute"] == 0
    assert hass.services.calls[0][2]["slots"][0]["duration"] == 1

    hass.services.calls.clear()
    assert asyncio.run(controller.set_backup_mode()) is True
    assert hass.services.calls[0][2]["slots"][0]["duration"] == 1


@pytest.mark.parametrize("now,end", [
    (datetime(2026, 11, 19, 14, 52), datetime(2026, 11, 19, 18, 30)),
    (datetime(2026, 11, 19, 21, 10), datetime(2026, 11, 20, 0, 0)),
    (datetime(2026, 11, 19, 23, 40), datetime(2026, 11, 20, 0, 0)),
])
def test_slot_end_matches_the_longest_slot_the_controller_writes(now, end):
    assert solplanet_slot_end(now) == end


def test_optimizer_block_longer_than_a_slot_dispatches_the_longest_slot():
    hass = _FakeHass()
    controller = _controller(hass)

    assert asyncio.run(controller.force_charge(300, 3000, bounded=True)) is True
    assert hass.services.calls[0][2]["slots"][0]["duration"] == 4

    hass.services.calls.clear()
    controller._current_slot_start = lambda: (3, 21, 0)
    assert asyncio.run(controller.force_discharge(300, 3000, bounded=True)) is True
    assert hass.services.calls[0][2]["slots"][0]["duration"] == 3


def test_manual_request_longer_than_a_slot_is_rejected_without_writing():
    hass = _FakeHass()
    controller = _controller(hass)

    assert asyncio.run(controller.force_charge(300, 3000)) is False
    assert asyncio.run(controller.force_discharge(480, 3000)) is False
    assert hass.services.calls == []


def test_temporary_slot_replaces_the_day_and_sets_both_power_limits():
    hass = _FakeHass()
    hass.states.get(
        "binary_sensor.battery_eq1_schedule_configured"
    ).attributes["raw_schedule"]["Thu"] = [
        0x3C02 + (8 * 0x1000000) + 0x3C00
    ]
    controller = _controller(hass)

    assert asyncio.run(controller.force_discharge(30, 8000))

    assert hass.services.calls[0][2]["slots"] == [
        {
            "start_hour": 14,
            "start_minute": 30,
            "duration": 1,
            "mode": "discharge",
        },
    ]
    assert hass.services.calls[0][2]["pout"] == 8000
    assert hass.services.calls[0][2]["pin"] == 5000


def test_force_discharge_respects_requested_power():
    hass = _FakeHass()
    controller = _controller(hass, inverter_ac_limit_kw=10)

    assert asyncio.run(controller.force_discharge(30, 8000))
    assert hass.services.calls[0][2]["pout"] == 8000

    hass.services.calls.clear()
    assert asyncio.run(controller.force_discharge(30, 3000))
    assert hass.services.calls[0][2]["pout"] == 3000


def test_force_discharge_caps_requested_power():
    hass = _FakeHass()
    controller = _controller(hass)

    assert asyncio.run(controller.force_discharge(30, 8000))
    assert hass.services.calls[0][2]["pout"] == 8000

    hass.services.calls.clear()
    assert asyncio.run(controller.force_discharge(30, 12000))
    assert hass.services.calls[0][2]["pout"] == 10000


def test_power_change_threshold():
    hass = _FakeHass()
    controller = _controller(hass, inverter_ac_limit_kw=10)

    assert asyncio.run(controller.force_discharge(60, 8000))
    assert controller.discharge_power_changed(8000) is False
    assert controller.discharge_power_changed(8100) is False
    assert controller.discharge_power_changed(8101) is True


def test_power_refresh_updates_number_without_replacing_schedule_and_retries(monkeypatch):
    hass = _FakeHass()
    controller = _controller(hass, inverter_ac_limit_kw=10)

    assert asyncio.run(controller.force_discharge(60, 6000))
    assert controller.discharge_power_changed(8000)

    original_call = hass.services.async_call

    async def failed_call(domain, service, data, blocking=True):
        if domain == "number" and service == "set_value":
            raise RuntimeError("power write failed")
        return await original_call(domain, service, data, blocking=blocking)

    monkeypatch.setattr(hass.services, "async_call", failed_call)
    assert not asyncio.run(
        controller.update_discharge_power(8000)
    )
    assert controller.discharge_power_changed(8000)

    monkeypatch.setattr(hass.services, "async_call", original_call)
    assert asyncio.run(
        controller.update_discharge_power(8000)
    )
    schedule_writes = [
        data for domain, service, data in hass.services.calls
        if domain == "solplanet" and service == "replace_schedule_day"
    ]
    assert [write["pout"] for write in schedule_writes] == [6000]
    assert hass.services.calls[-1] == (
        "number", "set_value",
        {"entity_id": "number.battery_eq1_schedule_output_power", "value": 8000},
    )
    assert not controller.discharge_power_changed(8000)


def test_power_update_rejects_non_discharge_mode_and_caps_power():
    hass = _FakeHass()
    controller = _controller(hass)
    assert not asyncio.run(controller.update_discharge_power(1000))
    assert hass.services.calls == []
    assert asyncio.run(controller.force_discharge(60, 8000))
    hass.states.set("select.battery_eq1_work_mode", "Self-consumption mode")
    assert not asyncio.run(controller.update_discharge_power(9000))
    assert len(hass.services.calls) == 2
    hass.states.set("select.battery_eq1_work_mode", "Custom mode")
    assert asyncio.run(controller.update_discharge_power(12000))
    assert hass.services.calls[-1][2]["value"] == 10000


def test_temporary_slot_replaces_an_overlapping_existing_schedule():
    hass = _FakeHass()
    hass.states.get(
        "binary_sensor.battery_eq1_schedule_configured"
    ).attributes["raw_schedule"]["Thu"] = [
        0x3C02 + (14 * 0x1000000) + 0x1E0000
    ]
    controller = _controller(hass)

    assert asyncio.run(controller.force_charge(30, 3000))
    assert hass.services.calls[0][0:2] == ("solplanet", "replace_schedule_day")
    assert hass.services.calls[0][2]["slots"] == [
        {
            "start_hour": 14,
            "start_minute": 30,
            "duration": 1,
            "mode": "charge",
        }
    ]


def test_hold_creates_a_zero_power_slot():
    hass = _FakeHass()
    controller = _controller(hass)

    assert asyncio.run(controller.set_backup_mode())

    schedule_call = hass.services.calls[0]
    assert schedule_call[0:2] == ("solplanet", "replace_schedule_day")
    assert schedule_call[2]["slots"] == [
        {
            "start_hour": 14,
            "start_minute": 30,
            "duration": 4,
            "mode": "charge",
        }
    ]
    assert schedule_call[2]["pin"] == 0
    assert schedule_call[2]["pout"] == 0


def test_schedule_actions_are_required():
    hass = _FakeHass()
    hass.services = _FakeServices(hass.states, replace_schedule=False)
    controller = _controller(hass)

    try:
        asyncio.run(controller.connect())
    except ValueError as exc:
        assert str(exc) == "solplanet_schedule_service_unavailable"
    else:
        raise AssertionError("Expected missing schedule action to fail")


def test_clear_schedule_action_is_required():
    hass = _FakeHass()
    hass.services = _FakeServices(hass.states, clear_schedule=False)
    controller = _controller(hass)

    try:
        asyncio.run(controller.connect())
    except ValueError as exc:
        assert str(exc) == "solplanet_schedule_service_unavailable"
    else:
        raise AssertionError("Expected missing Clear Schedule action to fail")


def _solplanet_coordinator_methods():
    import ast
    import logging
    import time

    source = Path("custom_components/power_sync/coordinator.py").read_text()
    tree = ast.parse(source)
    cls = next(
        n
        for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "SolplanetEnergyCoordinator"
    )
    names = {
        "force_discharge", "force_charge", "restore_normal",
        "_refresh_export_from_live_pv", "_low_solar_export_allowed", "_export_sample",
    }
    funcs = [n for n in cls.body if getattr(n, "name", None) in names]
    solplanet_telemetry_class = next(
        n for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "SolplanetTelemetryCoordinator"
    )
    funcs.extend(
        n for n in solplanet_telemetry_class.body
        if getattr(n, "name", None) == "_power_unit_supported"
    )
    telemetry_class = next(
        n for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "CustomEntityEnergyCoordinator"
    )
    funcs.extend(
        n for n in telemetry_class.body if getattr(n, "name", None) == "_read_numeric_state"
    )
    funcs.extend(
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "normalize_custom_power_kw"
    )
    import math
    from power_sync.battery_telemetry import oldest_entity_report
    ns = {
        "time": time, "math": math, "_LOGGER": logging.getLogger("t"),
        "ExportSample": ExportSample,
        "oldest_entity_report": oldest_entity_report, "datetime": datetime,
        "DOMAIN": "power_sync", "__package__": "power_sync",
        "dt_util": SimpleNamespace(
            utcnow=lambda: datetime(2026, 11, 19, 14, 52, tzinfo=timezone.utc)
        ),
    }
    exec(compile(ast.Module(body=funcs, type_ignores=[]), "c", "exec"), ns)
    return ns


def _live_test_setup(monkeypatch):
    ns = _solplanet_coordinator_methods()
    hass = _FakeHass()
    hass.data = {"power_sync": {"entry": {}}}
    controller = _controller(hass)
    clock = SimpleNamespace(now=datetime(2026, 11, 19, 14, 52, tzinfo=timezone.utc))
    monkeypatch.setattr(ns["dt_util"], "utcnow", lambda: clock.now)
    fake = SimpleNamespace(
        hass=hass, _entry_id="entry", _controller=controller,
        _control_lock=asyncio.Lock(), _export_request=None, _export_feedback=None,
        _export_telemetry_stale=False,
        _dynamic_export_adjustment=True,
        _native_control_allowed=lambda _n: True,
        _source_entities={
            "solar_power": "sensor.battery_eq1_pv_power",
            "battery_power": "sensor.battery_eq1_battery_power",
        },
    )
    fake._read_numeric_state = lambda key: ns["_read_numeric_state"](fake, key)
    fake._power_unit_supported = ns["_power_unit_supported"]
    fake._export_sample = lambda now: ns["_export_sample"](fake, now)
    fake._low_solar_export_allowed = lambda sample: ns["_low_solar_export_allowed"](fake, sample)
    return ns, hass, fake, clock


def test_live_export_fixture_does_not_depend_on_other_home_assistant_stubs(monkeypatch):
    monkeypatch.setitem(sys.modules, "homeassistant.util.dt", types.ModuleType("homeassistant.util.dt"))
    ns, _, _, clock = _live_test_setup(monkeypatch)
    assert ns["dt_util"].utcnow() == clock.now


@pytest.mark.parametrize("dynamic", [True, False])
def test_coordinator_forwards_bounded_optimizer_commands(monkeypatch, dynamic):
    ns, hass, fake, clock = _live_test_setup(monkeypatch)
    fake._dynamic_export_adjustment = dynamic
    ns["dt_util"].now = lambda: clock.now

    async def exercise():
        assert await ns["force_discharge"](fake, 300, 10000, bounded=True)
        assert hass.services.calls[0][2]["slots"][0]["duration"] == 4
        assert await ns["force_charge"](fake, 300, 2000, bounded=True)
        assert hass.services.calls[2][2]["slots"][0]["duration"] == 4
        assert fake._export_request is None

    asyncio.run(exercise())


def test_bounded_feedback_expires_at_actual_schedule_end(monkeypatch):
    ns, hass, fake, clock = _live_test_setup(monkeypatch)
    ns["dt_util"].now = lambda: clock.now
    elapsed = [0.0]
    ns["time"] = SimpleNamespace(monotonic=lambda: elapsed[0])

    async def exercise():
        assert await ns["force_discharge"](fake, 300, 10000, bounded=True)
        assert fake._export_request[1] == 3 * 3600 + 38 * 60
        elapsed[0] = fake._export_request[1]
        _report(hass, clock, solar=7000, battery=6438)
        await ns["_refresh_export_from_live_pv"](fake)
        assert len(hass.services.calls) == 2

    asyncio.run(exercise())


def _report(hass, clock, *, seconds=60, solar=4000, battery=5500, inverter=None):
    clock.now += timedelta(seconds=seconds)
    for suffix, value in (("pv_power", solar), ("battery_power", battery)):
        state = hass.states.get(f"sensor.battery_eq1_{suffix}")
        state.state = str(value)
        state.last_reported = clock.now
    inverter_state = hass.states.get("sensor.eq1_inverter_power")
    inverter_state.state = str(solar + battery if inverter is None else inverter)
    inverter_state.last_reported = clock.now


def test_live_export_adapts_probes_and_preserves_schedule(monkeypatch):
    ns, hass, fake, clock = _live_test_setup(monkeypatch)

    async def exercise():
        assert await ns["force_discharge"](fake, 60, 10000)
        assert hass.services.calls[0][2]["pout"] == 6438
        _report(hass, clock, solar=5000, battery=6438)
        await ns["_refresh_export_from_live_pv"](fake)
        assert hass.services.calls[-1][2]["value"] == 5588
        # A second coordinator tick with no new sample must not write.
        await ns["_refresh_export_from_live_pv"](fake)
        assert len(hass.services.calls) == 3
        _report(hass, clock, seconds=240, solar=5000, battery=5588)
        await ns["_refresh_export_from_live_pv"](fake)
        assert hass.services.calls[-1][2]["value"] == 5388
        # PV rises when battery export is probed down: reserve that capacity.
        _report(hass, clock, solar=5500, battery=5388)
        await ns["_refresh_export_from_live_pv"](fake)
        assert fake._controller._last_discharge_power_w == 5088
        assert fake._export_feedback.probe_baseline is None
        assert len([c for c in hass.services.calls if c[1] == "replace_schedule_day"]) == 1
        _report(hass, clock, solar=4000, battery=5088)
        await ns["_refresh_export_from_live_pv"](fake)
        assert hass.services.calls[-1][2]["value"] == 5338
    asyncio.run(exercise())


@pytest.mark.parametrize("telemetry_available", [True, False])
def test_disabled_dynamic_export_uses_request_without_refresh_or_probe(
    monkeypatch, telemetry_available,
):
    ns, hass, fake, clock = _live_test_setup(monkeypatch)
    fake._dynamic_export_adjustment = False
    if not telemetry_available:
        hass.states.get("sensor.battery_eq1_pv_power").state = "unavailable"

    async def exercise():
        assert await ns["force_discharge"](fake, 60, 12000)
        assert hass.services.calls[0][2]["pout"] == 10000
        assert fake._export_request is None
        assert fake._export_feedback is None
        calls = len(hass.services.calls)
        _report(hass, clock, seconds=360, solar=9000, battery=10000)
        await ns["_refresh_export_from_live_pv"](fake)
        assert len(hass.services.calls) == calls
        assert await ns["force_discharge"](fake, 60, 4000)
        schedule_calls = [c for c in hass.services.calls if c[1] == "replace_schedule_day"]
        assert schedule_calls[-1][2]["pout"] == 4000

    asyncio.run(exercise())


@pytest.mark.parametrize("initial", [True, False])
@pytest.mark.parametrize("pending", [True, False])
@pytest.mark.parametrize("connection_fails", [True, False])
def test_solplanet_dynamic_adjustment_options_round_trip(
    monkeypatch, initial, pending, connection_fails,
):
    import ast
    import voluptuous as vol

    source = (COMPONENT_ROOT / "config_flow.py").read_text()
    flow_class = next(
        node for node in ast.parse(source).body
        if isinstance(node, ast.ClassDef) and node.name == "PowerSyncOptionsFlow"
    )
    method = next(
        node for node in flow_class.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_step_solplanet_connection"
    )
    from power_sync import const

    namespace = dict(vars(const))
    namespace.update({
        "__package__": "power_sync",
        "Any": object,
        "FlowResult": dict,
        "vol": vol,
        "NumberSelector": lambda _config: vol.Coerce(float),
        "NumberSelectorConfig": lambda **kwargs: kwargs,
        "NumberSelectorMode": SimpleNamespace(BOX="box"),
        "BooleanSelector": lambda: bool,
    })
    helper = next(
        node for node in ast.parse(source).body
        if isinstance(node, ast.FunctionDef) and node.name == "_stored_wh_to_kwh"
    )
    exec(compile(ast.Module(body=[helper], type_ignores=[]), "config_flow.py", "exec"), namespace)
    exec(compile(ast.Module(body=[method], type_ignores=[]), "config_flow.py", "exec"), namespace)
    async def connect(_self):
        if connection_fails:
            raise ValueError("control entities unavailable")

    monkeypatch.setattr(SolplanetBatteryController, "connect", connect)
    key = const.CONF_SOLPLANET_DYNAMIC_EXPORT_ADJUSTMENT
    entry = SimpleNamespace(
        entry_id="entry",
        data={
            const.CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID: "solplanet-entry",
            const.CONF_OPTIMIZATION_BATTERY_CAPACITY_WH: 13500,
            key: initial,
        },
        options={key: not initial},
    )
    updates = []
    config_entries = SimpleNamespace(
        async_entries=lambda domain: [SimpleNamespace(entry_id="solplanet-entry")],
        async_update_entry=lambda entry, **kwargs: updates.append(kwargs),
    )
    flow = SimpleNamespace(
        hass=SimpleNamespace(config_entries=config_entries),
        config_entry=entry,
        _get_option=lambda name, default=None: entry.options.get(name, entry.data.get(name, default)),
        _schedule_entry_reload=lambda: updates.append("reload"),
        async_show_form=lambda **kwargs: kwargs,
        async_create_entry=lambda **kwargs: kwargs,
    )
    if pending:
        flow._pending_solplanet_profile_updates = {
            const.CONF_BATTERY_CONNECTION_PROFILE: "solplanet_control",
            const.CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID: "solplanet-entry",
            const.CONF_SOLPLANET_PROFILE_EXPLICIT: True,
        }

        async def save_profile(values):
            updates.append(values)
            return {"type": "create_entry"}

        flow._save_connection_profile_and_reload = save_profile

    async def exercise():
        form = await namespace["async_step_solplanet_connection"](flow)
        values = form["data_schema"]({})
        assert values[key] is (not initial)
        values[key] = initial
        result = await namespace["async_step_solplanet_connection"](flow, values)
        if connection_fails:
            assert result["errors"]["base"] == "solplanet_connect_failed"
            assert updates == []
        elif pending:
            assert result["type"] == "create_entry"
            assert updates[0][key] is initial
            assert updates[0][const.CONF_BATTERY_CONNECTION_PROFILE] == "solplanet_control"
            assert updates[0][const.CONF_SOLPLANET_BATTERY_CAPACITY_KWH] == 13.5
        else:
            assert updates[0]["data"][key] is initial
            assert key not in updates[0]["options"]
            assert key not in result["data"]
            assert updates[1] == "reload"

    asyncio.run(exercise())


@pytest.mark.parametrize("configured", [None, True, False])
def test_solplanet_dynamic_adjustment_setup_persists_choice(monkeypatch, configured):
    import ast
    import voluptuous as vol

    flow_class = next(
        node for node in ast.parse((COMPONENT_ROOT / "config_flow.py").read_text()).body
        if isinstance(node, ast.ClassDef) and node.name == "PowerSyncConfigFlow"
    )
    method = next(
        node for node in flow_class.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_step_solplanet_battery"
    )
    from power_sync import const

    namespace = dict(vars(const))
    namespace.update({
        "__package__": "power_sync",
        "Any": object,
        "FlowResult": dict,
        "vol": vol,
        "NumberSelector": lambda _config: vol.Coerce(float),
        "NumberSelectorConfig": lambda **kwargs: kwargs,
        "NumberSelectorMode": SimpleNamespace(BOX="box"),
        "BooleanSelector": lambda: bool,
    })
    exec(compile(ast.Module(body=[method], type_ignores=[]), "config_flow.py", "exec"), namespace)
    monkeypatch.setattr(SolplanetBatteryController, "connect", lambda self: asyncio.sleep(0))
    flow = SimpleNamespace(
        hass=SimpleNamespace(config_entries=SimpleNamespace(
            async_get_entry=lambda _: SimpleNamespace(domain="solplanet"),
            async_entries=lambda _: [SimpleNamespace(domain="solplanet")],
        )),
        _battery_profile_data={const.CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID: "solplanet-entry"},
        _ml_options={const.CONF_OPTIMIZATION_BATTERY_CAPACITY_WH: 13500},
        async_show_form=lambda **kwargs: kwargs,
        _create_final_entry=lambda: "created",
    )
    key = const.CONF_SOLPLANET_DYNAMIC_EXPORT_ADJUSTMENT

    async def exercise():
        form = await namespace["async_step_solplanet_battery"](flow)
        assert form["data_schema"]({})[key] is True
        user_input = {} if configured is None else {key: configured}
        assert await namespace["async_step_solplanet_battery"](flow, user_input) == "created"
        assert flow._solplanet_data[key] is (True if configured is None else configured)
        assert flow._solplanet_data[const.CONF_SOLPLANET_BATTERY_CAPACITY_KWH] == 13.5

    asyncio.run(exercise())


def test_initial_limit_uses_dc_capacity_and_caps_at_request():
    from power_sync.inverters.solplanet_feedback import SolplanetExportFeedback

    now = datetime(2026, 11, 19, 14, 52, tzinfo=timezone.utc)
    feedback = SolplanetExportFeedback(10000)
    sample = ExportSample(0, 0, now)
    assert feedback.initial_limit(12000, sample) == int(10000 / 0.94 - 200)
    assert feedback.initial_limit(9500, sample) == 9500


def test_pv_headroom_does_not_depend_on_inverter_ac(monkeypatch):
    ns, hass, fake, clock = _live_test_setup(monkeypatch)

    async def exercise():
        assert await ns["force_discharge"](fake, 60, 10000)
        _report(hass, clock, solar=7000, battery=5500, inverter=1000)
        await ns["_refresh_export_from_live_pv"](fake)
        assert hass.services.calls[-1][2]["value"] == 3588
        _report(hass, clock, solar=7000, battery=3588, inverter=9900)
        await ns["_refresh_export_from_live_pv"](fake)
        assert fake._controller._last_discharge_power_w == 3588
    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("solar_w", "forecast", "bypass"),
    [
        (199, 0.199, True), (200, 0.1, False), (199, 0.2, False),
        (199, None, False), (199, float("nan"), False),
        (199, -0.1, False), (199, True, False),
    ],
)
def test_low_solar_bypass_requires_fresh_forecast_and_live_pv(
    monkeypatch, solar_w, forecast, bypass,
):
    ns, hass, fake, clock = _live_test_setup(monkeypatch)
    hass.data["power_sync"]["entry"]["optimization_coordinator"] = SimpleNamespace(
        get_current_solar_forecast_kw=lambda: forecast,
    )
    hass.states.get("sensor.battery_eq1_pv_power").state = str(solar_w)

    async def exercise():
        assert await ns["force_discharge"](fake, 60, 10000)
        sample = fake._export_sample(clock.now)
        assert fake._low_solar_export_allowed(sample) is bypass
        expected = 10000 if bypass else int(min(10000, 10000 / 0.94 - solar_w - 200))
        assert hass.services.calls[0][2]["pout"] == expected

    asyncio.run(exercise())


def test_low_solar_refresh_restores_full_request_without_probe_or_tolerance(monkeypatch):
    ns, hass, fake, clock = _live_test_setup(monkeypatch)
    forecast = [1.0]
    hass.data["power_sync"]["entry"]["optimization_coordinator"] = SimpleNamespace(
        get_current_solar_forecast_kw=lambda: forecast[0],
    )

    async def exercise():
        assert await ns["force_discharge"](fake, 60, 10000)
        fake._controller._last_discharge_power_w = 9950
        forecast[0] = 0.1
        _report(hass, clock, seconds=300, solar=100, battery=9950)
        await ns["_refresh_export_from_live_pv"](fake)
        assert hass.services.calls[-1][2]["value"] == 10000
        _report(hass, clock, seconds=300, solar=100, battery=10000)
        await ns["_refresh_export_from_live_pv"](fake)
        assert len(hass.services.calls) == 3
        _report(hass, clock, solar=2000, battery=10000)
        await ns["_refresh_export_from_live_pv"](fake)
        assert hass.services.calls[-1][2]["value"] == 8588
    asyncio.run(exercise())


def test_low_solar_refresh_obeys_guard_and_rechecks_forecast(monkeypatch):
    ns, hass, fake, clock = _live_test_setup(monkeypatch)
    forecast = [1.0]
    hass.data["power_sync"]["entry"]["optimization_coordinator"] = SimpleNamespace(
        get_current_solar_forecast_kw=lambda: forecast[0],
    )

    class Guard:
        deny_on_recheck = True

        async def async_guard_write(self, requested, writer, **kwargs):
            if not kwargs and self.deny_on_recheck:
                forecast[0] = None
            return await writer(min(requested, 7000))

    guard = Guard()
    hass.data["power_sync"]["entry"]["network_export_guard"] = guard

    async def exercise():
        assert await ns["force_discharge"](fake, 60, 10000)
        forecast[0] = 0.1
        _report(hass, clock, solar=100, battery=5500)
        await ns["_refresh_export_from_live_pv"](fake)
        assert len(hass.services.calls) == 2
        guard.deny_on_recheck = False
        forecast[0] = 0.1
        await ns["_refresh_export_from_live_pv"](fake)
        assert hass.services.calls[-1][2]["value"] == 7000
    asyncio.run(exercise())


def test_low_solar_continuation_and_stale_telemetry_hold(monkeypatch):
    ns, hass, fake, clock = _live_test_setup(monkeypatch)
    forecast = [1.0]
    hass.data["power_sync"]["entry"]["optimization_coordinator"] = SimpleNamespace(
        get_current_solar_forecast_kw=lambda: forecast[0],
    )

    async def exercise():
        assert await ns["force_discharge"](fake, 60, 10000)
        assert fake._controller._last_discharge_power_w == 6438
        forecast[0] = 0.1
        _report(hass, clock, solar=100, battery=5500)
        assert await ns["force_discharge"](fake, 60, 12000)
        assert fake._controller._last_discharge_power_w == 10000
        clock.now += timedelta(seconds=151)
        await ns["_refresh_export_from_live_pv"](fake)
        assert fake._controller._last_discharge_power_w == 10000
        assert fake._export_telemetry_stale
        assert await ns["force_discharge"](fake, 60, 10000)
        assert fake._controller._last_discharge_power_w == 10000

    asyncio.run(exercise())


def test_low_solar_cancels_active_probe_and_normal_probes_resume(monkeypatch):
    ns, hass, fake, clock = _live_test_setup(monkeypatch)
    forecast = [1.0]
    hass.data["power_sync"]["entry"]["optimization_coordinator"] = SimpleNamespace(
        get_current_solar_forecast_kw=lambda: forecast[0],
    )

    async def exercise():
        assert await ns["force_discharge"](fake, 60, 10000)
        _report(hass, clock, seconds=300, solar=4000, battery=6438)
        await ns["_refresh_export_from_live_pv"](fake)
        assert fake._export_feedback.probe_baseline is not None
        forecast[0] = 0.1
        _report(hass, clock, solar=100, battery=6238)
        await ns["_refresh_export_from_live_pv"](fake)
        assert fake._controller._last_discharge_power_w == 10000
        assert fake._export_feedback.probe_baseline is None
        forecast[0] = None
        _report(hass, clock, seconds=300, solar=800, battery=10000)
        await ns["_refresh_export_from_live_pv"](fake)
        assert fake._controller._last_discharge_power_w == 9788
        _report(hass, clock, seconds=60, solar=800, battery=9788)
        await ns["_refresh_export_from_live_pv"](fake)
        assert fake._controller._last_discharge_power_w == 9588
        assert fake._export_feedback.probe_baseline is not None

    asyncio.run(exercise())


def test_export_info_logs_show_request_headroom_and_guarded_result(monkeypatch, caplog):
    import logging
    ns, hass, fake, clock = _live_test_setup(monkeypatch)
    caplog.set_level(logging.INFO, logger="t")

    class Guard:
        async def async_guard_write(self, requested, writer, **kwargs):
            return await writer(min(requested, 2500))

    hass.data["power_sync"]["entry"]["network_export_guard"] = Guard()

    async def exercise():
        assert await ns["force_discharge"](fake, 60, 10000)
        _report(hass, clock, solar=7000, battery=5500)
        await ns["_refresh_export_from_live_pv"](fake)
        _report(hass, clock, solar=7000, battery=2500)
        await ns["_refresh_export_from_live_pv"](fake)

    asyncio.run(exercise())
    messages = [record.getMessage() for record in caplog.records]
    initial = next(message for message in messages if "initial decision" in message)
    assert "measured_pv=4000 W" in initial
    assert "initial_reserve=200 W" in initial
    assert "requested_export=10000 W" in initial
    assert "calculated_battery_limit=6438 W" in initial
    assert "schedule_write=succeeded" in initial
    decision = next(message for message in messages if "pv_headroom=3588 W" in message)
    for text in (
        "measured_pv=7000 W", "inverter_capacity=10000 W", "buffer=50 W",
        "requested_export=10000 W", "headroom_ceiling=3588 W",
        "previous_battery_limit=6438 W", "proposed_battery_limit=3588 W",
    ):
        assert text in decision
    result = next(message for message in messages if "guard_authorized=2500 W" in message)
    assert "applied_battery_limit=2500 W" in result
    assert "schedule_write=succeeded" in result
    assert any("decision=adjust" in message and "previous_battery_limit=2500 W" in message
               for message in messages)


def test_probe_log_reports_baseline_pv_used_for_headroom(monkeypatch, caplog):
    import logging
    from power_sync.inverters.solplanet_feedback import ExportSample

    ns, hass, fake, clock = _live_test_setup(monkeypatch)
    caplog.set_level(logging.INFO, logger="t")

    async def exercise():
        assert await ns["force_discharge"](fake, 60, 10000)
        fake._controller._last_discharge_power_w = 5088
        fake._export_feedback.probe_baseline = ExportSample(5500, 5588, clock.now)
        _report(hass, clock, solar=4000, battery=5088)
        await ns["_refresh_export_from_live_pv"](fake)

    asyncio.run(exercise())
    message = next(record.getMessage() for record in caplog.records
                   if "Solplanet export decision:" in record.getMessage())
    assert "measured_pv=4000 W" in message
    assert "effective_pv=5500 W" in message
    assert "pv_headroom=5088 W" in message
    assert "decision=finish_probe" in message


@pytest.mark.parametrize(
    ("current_w", "solar_w", "requested_w", "expected"),
    [
        (5500, 7000, 10000, (3588, "adjust")),
        (5500, 4000, 10000, (5750, "adjust")),
        (5500, 4000, 5600, None),
        (5500, 5038, 10000, None),
        (5500, 5188, 10000, None),
        (5500, 5189, 10000, (5399, "adjust")),
        (5500, 12000, 10000, (0, "adjust")),
    ],
)
def test_pv_feedback_target_and_threshold(current_w, solar_w, requested_w, expected):
    from power_sync.inverters.solplanet_feedback import ExportSample, SolplanetExportFeedback

    now = datetime(2026, 11, 19, 14, 52, tzinfo=timezone.utc)
    sample = ExportSample(solar_w, current_w, now)
    feedback = SolplanetExportFeedback(10000)
    assert feedback.propose(sample, now, current_w, requested_w) == expected


def test_probe_preserves_pre_probe_pv_when_current_pv_falls():
    from power_sync.inverters.solplanet_feedback import ExportSample, SolplanetExportFeedback

    now = datetime(2026, 11, 19, 14, 52, tzinfo=timezone.utc)
    feedback = SolplanetExportFeedback(10000)
    feedback.probe_baseline = ExportSample(5500, 5588, now)
    later = now + timedelta(seconds=60)
    sample = ExportSample(4000, 5088, later)
    assert feedback.propose(sample, later, 5088, 10000) == (5088, "finish_probe")


@pytest.mark.parametrize(
    ("battery_after", "expected"),
    [(5601, None), (5600, (5850, "finish_probe")), (5599, (5850, "finish_probe"))],
)
def test_200w_probe_requires_at_least_200w_battery_decrease(battery_after, expected):
    from power_sync.inverters.solplanet_feedback import ExportSample, SolplanetExportFeedback

    now = datetime(2026, 11, 19, 14, 52, tzinfo=timezone.utc)
    feedback = SolplanetExportFeedback(10000)
    feedback.schedule_written(now)
    probe_time = now + timedelta(seconds=300)
    baseline = ExportSample(4000, 5800, probe_time)
    assert feedback.propose(baseline, probe_time, 5800, 10000) == (5600, "probe")
    feedback.applied(baseline, probe_time, "probe", wrote=True)
    later = probe_time + timedelta(seconds=60)
    sample = ExportSample(4000, battery_after, later)
    assert feedback.propose(sample, later, 5600, 10000) == expected


@pytest.mark.parametrize("inverter_state", ["missing", "unknown", "negative", "stale"])
def test_export_sample_does_not_require_inverter_ac(inverter_state, monkeypatch):
    _, hass, fake, clock = _live_test_setup(monkeypatch)
    inverter = hass.states.get("sensor.eq1_inverter_power")
    if inverter_state == "missing":
        hass.states._states.pop("sensor.eq1_inverter_power")
        hass.entity_registry._entries = [
            entry for entry in hass.entity_registry._entries
            if entry.entity_id != "sensor.eq1_inverter_power"
        ]
    elif inverter_state == "unknown":
        inverter.state = "unavailable"
    elif inverter_state == "negative":
        inverter.state = "-1"
    else:
        inverter.last_reported -= timedelta(seconds=151)
    assert fake._export_sample(clock.now).solar_w == 4000


@pytest.mark.parametrize(
    ("unit", "value"),
    [("W", "50"), ("kW", "0.05"), ("MW", "0.00005")],
)
def test_export_sample_normalizes_low_power_units(monkeypatch, unit, value):
    _, hass, fake, clock = _live_test_setup(monkeypatch)
    for entity_id in ("sensor.battery_eq1_pv_power", "sensor.battery_eq1_battery_power"):
        state = hass.states.get(entity_id)
        state.state = value
        state.attributes["unit_of_measurement"] = unit
    sample = fake._export_sample(clock.now)
    assert sample.solar_w == pytest.approx(50)
    assert sample.battery_w == pytest.approx(50)


def test_live_export_stale_samples_and_continuation_hold_limit(monkeypatch):
    ns, hass, fake, clock = _live_test_setup(monkeypatch)

    async def exercise():
        assert await ns["force_discharge"](fake, 60, 10000)
        clock.now += timedelta(seconds=300)
        await ns["_refresh_export_from_live_pv"](fake)
        assert fake._export_telemetry_stale
        assert len(hass.services.calls) == 2
        assert await ns["force_discharge"](fake, 60, 10000)
        assert hass.services.calls[-2][2]["pout"] == 6438
        _report(hass, clock, solar=7000, battery=5500)
        await ns["_refresh_export_from_live_pv"](fake)
        assert hass.services.calls[-1][2]["value"] == 3588
        assert not fake._export_telemetry_stale
    asyncio.run(exercise())


def test_live_export_without_initial_telemetry_caps_at_request(monkeypatch):
    ns, hass, fake, clock = _live_test_setup(monkeypatch)
    hass.states.get("sensor.battery_eq1_pv_power").state = "unavailable"
    assert asyncio.run(ns["force_discharge"](fake, 60, 10000))
    assert hass.services.calls[0][2]["pout"] == 10000
    assert fake._export_telemetry_stale


@pytest.mark.parametrize("problem", ["stale", "future", "skew", "unknown", "nan", "negative", "unit"])
def test_export_sample_rejects_bad_or_unpaired_readings(monkeypatch, problem):
    ns, hass, fake, clock = _live_test_setup(monkeypatch)
    controller = fake._controller
    assert asyncio.run(controller.connect())
    solar = hass.states.get("sensor.battery_eq1_pv_power")
    battery = hass.states.get("sensor.battery_eq1_battery_power")
    if problem == "stale":
        solar.last_reported -= timedelta(seconds=151)
        battery.last_reported = solar.last_reported
    elif problem == "future":
        solar.last_reported += timedelta(seconds=1)
        battery.last_reported = solar.last_reported
    elif problem == "skew":
        solar.last_reported -= timedelta(seconds=31)
    elif problem == "unknown":
        battery.state = "unavailable"
    elif problem == "nan":
        solar.state = "nan"
    elif problem == "unit":
        solar.attributes["unit_of_measurement"] = ""
    else:
        solar.state = "-1"
    assert fake._export_sample(clock.now) is None


def test_probe_waits_for_battery_response_and_abandons_after_three_samples(monkeypatch):
    ns, hass, fake, clock = _live_test_setup(monkeypatch)

    async def exercise():
        assert await ns["force_discharge"](fake, 60, 10000)
        _report(hass, clock, seconds=300, solar=4000, battery=6438)
        await ns["_refresh_export_from_live_pv"](fake)
        assert hass.services.calls[-1][2]["value"] == 6238
        for _ in range(3):
            _report(hass, clock, solar=4200, battery=6438)
            await ns["_refresh_export_from_live_pv"](fake)
        assert fake._export_feedback.probe_baseline is None
        assert fake._controller._last_discharge_power_w == 6238
        assert len(hass.services.calls) == 3
    asyncio.run(exercise())


def test_pv_increase_reduces_limit_even_if_probe_battery_response_is_unconfirmed(monkeypatch):
    ns, hass, fake, clock = _live_test_setup(monkeypatch)

    async def exercise():
        assert await ns["force_discharge"](fake, 60, 10000)
        _report(hass, clock, seconds=300, solar=4000, battery=6438)
        await ns["_refresh_export_from_live_pv"](fake)
        assert hass.services.calls[-1][2]["value"] == 6238
        _report(hass, clock, solar=7000, battery=6438)
        await ns["_refresh_export_from_live_pv"](fake)
        assert hass.services.calls[-1][2]["value"] == 3588
    asyncio.run(exercise())


def test_failed_live_write_retries_same_fresh_sample(monkeypatch):
    ns, hass, fake, clock = _live_test_setup(monkeypatch)
    original = hass.services.async_call
    failures = [True]

    async def flaky(domain, service, data, blocking=True):
        if domain == "number" and failures[0]:
            raise RuntimeError("write failed")
        return await original(domain, service, data, blocking=blocking)

    async def exercise():
        assert await ns["force_discharge"](fake, 60, 10000)
        monkeypatch.setattr(hass.services, "async_call", flaky)
        _report(hass, clock, solar=6000)
        await ns["_refresh_export_from_live_pv"](fake)
        assert fake._controller._last_discharge_power_w == 6438
        failures[0] = False
        await ns["_refresh_export_from_live_pv"](fake)
        assert hass.services.calls[-1][2]["value"] == 4588
    asyncio.run(exercise())


def test_guard_clamps_live_updates_and_expired_export_is_not_refreshed(monkeypatch):
    import time
    ns, hass, fake, clock = _live_test_setup(monkeypatch)

    class Guard:
        async def async_guard_write(self, requested, writer, **kwargs):
            return await writer(min(requested, 3000))

    hass.data["power_sync"]["entry"]["network_export_guard"] = Guard()

    async def exercise():
        assert await ns["force_discharge"](fake, 60, 10000)
        _report(hass, clock, solar=6000)
        await ns["_refresh_export_from_live_pv"](fake)
        assert hass.services.calls[-1][2]["value"] == 3000
        fake._export_request = (10000, time.monotonic() - 1)
        _report(hass, clock, solar=8000)
        await ns["_refresh_export_from_live_pv"](fake)
        assert len(hass.services.calls) == 3
    asyncio.run(exercise())


def test_active_guard_cannot_block_a_reduction_to_zero(monkeypatch):
    ns, hass, fake, clock = _live_test_setup(monkeypatch)

    class Guard:
        calls = []

        async def async_guard_write(self, requested, writer, **kwargs):
            # Like NetworkExportGuard while active: zero is never forwarded.
            self.calls.append(requested)
            if requested <= 0:
                return False
            return await writer(requested)

    hass.data["power_sync"]["entry"]["network_export_guard"] = Guard()

    async def exercise():
        assert await ns["force_discharge"](fake, 60, 10000)
        assert hass.services.calls[0][2]["pout"] > 0
        _report(hass, clock, solar=11000)
        await ns["_refresh_export_from_live_pv"](fake)
        assert hass.services.calls[-1][2]["value"] == 0
        assert fake._controller._last_discharge_power_w == 0
        assert 0 not in Guard.calls
    asyncio.run(exercise())


def test_guard_wait_does_not_apply_stale_sample(monkeypatch):
    ns, hass, fake, clock = _live_test_setup(monkeypatch)

    class Guard:
        async def async_guard_write(self, requested, writer, **kwargs):
            if not kwargs:
                clock.now += timedelta(seconds=151)
            return await writer(requested)

    hass.data["power_sync"]["entry"]["network_export_guard"] = Guard()

    async def exercise():
        assert await ns["force_discharge"](fake, 60, 10000)
        _report(hass, clock, solar=6000)
        await ns["_refresh_export_from_live_pv"](fake)
        assert len(hass.services.calls) == 2
    asyncio.run(exercise())


def test_live_refresh_obeys_guard_and_does_not_revive_replaced_export(monkeypatch):
    ns, hass, fake, clock = _live_test_setup(monkeypatch)

    class Guard:
        mode = "deny"

        async def async_guard_write(self, requested, writer, **kwargs):
            if self.mode == "deny":
                return False
            if self.mode == "replace":
                assert await ns["force_charge"](fake, 30, 2000)
            return await writer(requested)

    guard = Guard()
    hass.data = {"power_sync": {"entry": {"network_export_guard": guard}}}

    async def exercise():
        assert await ns["force_discharge"](fake, 60, 10000)
        _report(hass, clock, solar=6000)
        await ns["_refresh_export_from_live_pv"](fake)
        assert len(hass.services.calls) == 2
        fake._native_control_allowed = lambda _n: False
        guard.mode = "allow"
        await ns["_refresh_export_from_live_pv"](fake)
        assert len(hass.services.calls) == 2
        fake._native_control_allowed = lambda _n: True
        guard.mode = "replace"
        await ns["_refresh_export_from_live_pv"](fake)
        assert fake._export_request is None
        assert hass.services.calls[-2][0:2] == ("solplanet", "replace_schedule_day")
        assert hass.services.calls[-2][2]["slots"][0]["mode"] == "charge"
        assert hass.services.calls[-1][0:2] == ("select", "select_option")
    asyncio.run(exercise())


def test_live_refresh_rechecks_guard_after_waiting_for_control_lock(monkeypatch):
    ns, hass, fake, clock = _live_test_setup(monkeypatch)

    class Guard:
        calls = 0

        async def async_guard_write(self, requested, writer, **kwargs):
            self.calls += 1
            if self.calls == 2:
                assert kwargs["stop_on_fault"] is False
                return False
            return await writer(requested)

    guard = Guard()
    hass.data = {"power_sync": {"entry": {"network_export_guard": guard}}}

    async def exercise():
        assert await ns["force_discharge"](fake, 60, 10000)
        _report(hass, clock, solar=6000)
        await ns["_refresh_export_from_live_pv"](fake)
        assert guard.calls == 2
        assert len(hass.services.calls) == 2
        assert fake._controller.discharge_power_changed(3800)
    asyncio.run(exercise())


@pytest.mark.parametrize("efficiency,expected", [(0.94, 10438), (1.0, 9800), (0.9, 10911)])
def test_initial_limit_uses_configured_inverter_efficiency(efficiency, expected):
    from power_sync.inverters.solplanet_feedback import SolplanetExportFeedback

    feedback = SolplanetExportFeedback(10000, efficiency)

    assert feedback.initial_limit(20000, None) == expected
