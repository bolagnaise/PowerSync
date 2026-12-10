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
) -> SolplanetBatteryController:
    return SolplanetBatteryController(
        hass,
        "solplanet-entry",
        battery_capacity_kwh=51.2,
        max_charge_kw=5,
        max_discharge_kw=10,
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
    controller = _controller(hass)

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


@pytest.mark.parametrize("pending", [True, False])
@pytest.mark.parametrize("connection_fails", [True, False])
def test_solplanet_connection_options_round_trip(
    monkeypatch, pending, connection_fails,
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
    key = "solplanet_dynamic_export_adjustment"
    entry = SimpleNamespace(
        entry_id="entry",
        data={
            const.CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID: "solplanet-entry",
            const.CONF_OPTIMIZATION_BATTERY_CAPACITY_WH: 13500,
            key: True,
        },
        options={key: False},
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
        assert key not in values
        result = await namespace["async_step_solplanet_connection"](flow, values)
        if connection_fails:
            assert result["errors"]["base"] == "solplanet_connect_failed"
            assert updates == []
        elif pending:
            assert result["type"] == "create_entry"
            assert key not in updates[0]
            assert updates[0][const.CONF_BATTERY_CONNECTION_PROFILE] == "solplanet_control"
            assert updates[0][const.CONF_SOLPLANET_BATTERY_CAPACITY_KWH] == 13.5
        else:
            assert updates[0]["data"][key] is True
            assert updates[0]["options"][key] is False
            assert updates[1] == "reload"

    asyncio.run(exercise())


def test_solplanet_setup_saves_capacity_without_feedback_settings(monkeypatch):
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
    key = "solplanet_dynamic_export_adjustment"

    async def exercise():
        form = await namespace["async_step_solplanet_battery"](flow)
        assert key not in form["data_schema"]({})
        assert await namespace["async_step_solplanet_battery"](flow, {}) == "created"
        assert key not in flow._solplanet_data
        assert flow._solplanet_data[const.CONF_SOLPLANET_BATTERY_CAPACITY_KWH] == 13.5

    asyncio.run(exercise())
