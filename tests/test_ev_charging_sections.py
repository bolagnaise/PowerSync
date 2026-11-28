"""The options EV charging screen groups each charger family in a section."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"
SOURCE = (ROOT / "config_flow.py").read_text()
EN = json.loads((ROOT / "translations" / "en.json").read_text())


def _const_values() -> dict[str, object]:
    values: dict[str, object] = {}
    for node in ast.parse((ROOT / "const.py").read_text()).body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    values[target.id] = node.value.value
    return values


def _helpers() -> dict[str, object]:
    """Execute the module-level EV section helpers with real constant values."""
    tree = ast.parse(SOURCE)
    wanted = {
        "_EV_CHARGING_TOP_LEVEL_FIELDS",
        "EV_CHARGING_SECTIONS",
        "_flatten_ev_charging_sections",
        "_ev_charging_expanded_sections",
    }
    nodes = [
        node for node in tree.body
        if (isinstance(node, ast.FunctionDef) and node.name in wanted)
        or (isinstance(node, (ast.Assign, ast.AnnAssign)) and any(
            isinstance(t, ast.Name) and t.id in wanted
            for t in (node.targets if isinstance(node, ast.Assign) else [node.target])
        ))
    ]
    assert len(nodes) == len(wanted)
    namespace: dict[str, object] = {"Any": object, **_const_values()}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "config_flow", "exec"), namespace)
    return namespace


def _form_fields() -> set[str]:
    start = SOURCE.index("    async def async_step_ev_charging(")
    end = SOURCE.index("    async def async_step_ev_load_management(")
    names = set(re.findall(r"vol\.Optional\(\s*(CONF_\w+)", SOURCE[start:end]))
    consts = _const_values()
    return {consts[name] for name in names}


def test_every_ev_form_field_is_top_level_or_in_one_section():
    helpers = _helpers()
    sections = helpers["EV_CHARGING_SECTIONS"]
    placed = [field for fields in sections.values() for field in fields]
    placed += list(helpers["_EV_CHARGING_TOP_LEVEL_FIELDS"])
    assert len(placed) == len(set(placed))
    assert _form_fields() == set(placed)


def test_every_ev_section_and_field_has_text():
    helpers = _helpers()
    step = EN["options"]["step"]["ev_charging"]
    for field in helpers["_EV_CHARGING_TOP_LEVEL_FIELDS"]:
        assert field in step["data"]
    for name, fields in helpers["EV_CHARGING_SECTIONS"].items():
        text = step["sections"][name]
        assert text["name"] and text["description"]
        assert set(fields) == set(text["data"]), name
        assert set(fields) == set(text["data_description"]), name


def test_section_input_is_flattened_to_stored_option_keys():
    helpers = _helpers()
    flat = helpers["_flatten_ev_charging_sections"]({
        "ev_provider": "both",
        "tesla_esphome_ble": {"tesla_ble_entity_prefix": "car_a"},
        "generic_charger": {"generic_charger_enabled": True},
    })
    assert flat == {
        "ev_provider": "both",
        "tesla_ble_entity_prefix": "car_a",
        "generic_charger_enabled": True,
    }


def test_sections_in_use_or_with_errors_are_expanded():
    expanded = _helpers()["_ev_charging_expanded_sections"]
    assert expanded({"ev_provider": "teslemetry_bt"}, {}) == set()
    assert expanded({"ev_provider": "both", "ocpp_enabled": True}, {}) == {
        "tesla_esphome_ble", "ocpp_charger",
    }
    assert expanded(
        {"ev_provider": "fleet_api"},
        {"tesla_ble_vehicle_mapping": "invalid_tesla_ble_vehicle_mapping"},
    ) == {"tesla_esphome_ble"}
