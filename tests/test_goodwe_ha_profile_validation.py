"""The GoodWe HA profile and TCP forms report what is actually missing."""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_goodwe_entity_controller import (
    _empty_entity_registry,  # noqa: F401
    _install_registry,
    _load_goodwe_entity_module,
    _Hass,
    _State,
)

CONFIG_FLOW = (
    Path(__file__).resolve().parent.parent
    / "custom_components" / "power_sync" / "config_flow.py"
)
EMS = {
    "select.goodwe_ems_mode": _State("auto"),
    "number.goodwe_ems_power_limit": _State("0", "W"),
}


def _sensors(prefix: str) -> dict:
    return {
        f"sensor.{prefix}battery_state_of_charge": _State("55", "%"),
        f"sensor.{prefix}battery_power": _State("100", "W"),
        f"sensor.{prefix}active_power": _State("200", "W"),
    }


@pytest.fixture()
def flow():
    module, restore = _load_goodwe_entity_module()
    names = {
        "validate_goodwe_ha_profile",
        "_goodwe_ems_prefix_exists",
        "_goodwe_ems_prefix_candidates",
        "resolve_goodwe_ems_entity_prefix",
        "resolve_goodwe_ems_control_mode",
        "resolve_goodwe_ems_control_mode_for_protocol",
        "validate_goodwe_ems_entity_prefix",
        "validate_goodwe_ems_control_mode",
    }
    tree = ast.parse(CONFIG_FLOW.read_text(encoding="utf-8"))
    nodes = [n for n in tree.body if getattr(n, "name", None) in names]
    assert {n.name for n in nodes} == names

    async def telemetry_prefix(hass, prefix):
        controller = module.GoodWeEntityTelemetryController(hass, entity_prefix=prefix)
        try:
            await controller.connect()
        except ValueError:
            return ""
        return controller.entity_prefix

    ns = {
        "HomeAssistant": object,
        "_LOGGER": SimpleNamespace(warning=lambda *a: None),
        "GOODWE_EMS_CONTROL_DIRECT": "direct",
        "GOODWE_EMS_CONTROL_ENTITY": "entity",
        "resolve_goodwe_entity_telemetry_prefix": telemetry_prefix,
    }
    exec(compile(ast.Module(nodes, []), str(CONFIG_FLOW), "exec"), ns)  # noqa: S102
    yield SimpleNamespace(**{name: ns[name] for name in names})
    restore()


def _validate(flow, states, prefix):
    return asyncio.run(flow.validate_goodwe_ha_profile(_Hass(states), prefix))


def test_unprefixed_goodwe_sensors_are_accepted(flow, monkeypatch):
    sensors = _sensors("")
    _install_registry(monkeypatch, {eid: ("goodwe", "gw1") for eid in sensors})
    assert _validate(flow, {**sensors, **EMS}, "") == ("goodwe", None)


def test_prefixed_goodwe_sensors_are_accepted(flow):
    assert _validate(flow, {**_sensors("goodwe_"), **EMS}, "goodwe") == ("goodwe", None)


@pytest.mark.parametrize("prefix", ["", "goodwe"])
def test_missing_ems_controls_are_refused(flow, prefix):
    result = _validate(flow, _sensors("goodwe_"), prefix)
    assert result == ("", "goodwe_ems_entities_missing")


def test_missing_sensors_are_not_reported_as_missing_ems_controls(flow):
    assert _validate(flow, EMS, "goodwe") == ("", "battery_integration_missing_telemetry")


@pytest.mark.parametrize(
    ("protocol", "requested", "states", "expected", "error"),
    [
        # The form pre-fills "goodwe" even when no such entities exist.
        ("tcp", "direct", {}, "direct", None),
        ("tcp", "direct", EMS, "entity", None),
        ("tcp", "entity", {}, "entity", "goodwe_ems_entities_missing"),
        ("udp", "direct", EMS, "direct", None),
    ],
)
def test_direct_control_does_not_require_ems_entities(
    flow, protocol, requested, states, expected, error
):
    hass = _Hass(states)
    mode = flow.resolve_goodwe_ems_control_mode_for_protocol(
        hass, requested, "goodwe", protocol
    )
    assert mode == expected
    assert flow.validate_goodwe_ems_control_mode(hass, mode, "goodwe") == error


def test_both_profile_forms_use_the_shared_check():
    assert CONFIG_FLOW.read_text(encoding="utf-8").count(
        "await validate_goodwe_ha_profile("
    ) == 2
