"""The setup optimization screen uses the same sections as the options screen."""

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


def _module_helpers() -> dict[str, object]:
    wanted = {
        "OPTIMIZATION_SECTION_FIELDS",
        "_flatten_optimization_sections",
    }
    nodes = [
        node for node in ast.parse(SOURCE).body
        if (isinstance(node, ast.FunctionDef) and node.name in wanted)
        or (isinstance(node, ast.AnnAssign) and node.target.id in wanted)
    ]
    assert len(nodes) == len(wanted)
    namespace: dict[str, object] = {"Any": object, **_const_values()}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "config_flow", "exec"), namespace)
    return namespace


def _setup_fields() -> set[str]:
    start = SOURCE.index("    async def async_step_ml_options(")
    end = SOURCE.index('step_id="ml_options"', start)
    names = set(re.findall(r"vol\.(?:Optional|Required)\(\s*(CONF_\w+)", SOURCE[start:end]))
    consts = _const_values()
    return {consts[name] for name in names}


def test_every_setup_optimization_field_has_text_where_it_is_shown():
    sections = _module_helpers()["OPTIMIZATION_SECTION_FIELDS"]
    step = EN["config"]["step"]["ml_options"]
    for field in _setup_fields():
        home = [name for name, fields in sections.items() if field in fields]
        text = step["sections"][home[0]] if home else step
        assert field in text["data"], (field, home)


def test_setup_section_input_is_flattened():
    helpers = _module_helpers()
    assert helpers["_flatten_optimization_sections"]({
        "core_goals": {"optimization_provider": "powersync"},
        "reserve_controls": {"optimization_backup_reserve": 20},
        "unsectioned": 1,
    }) == {
        "optimization_provider": "powersync",
        "optimization_backup_reserve": 20,
        "unsectioned": 1,
    }


def test_setup_and_options_sections_share_names():
    setup = EN["config"]["step"]["ml_options"]["sections"]
    options = EN["options"]["step"]["optimization"]["sections"]
    for name, text in setup.items():
        assert text["name"] == options[name]["name"]


def test_setup_sections_match_the_options_screen_map():
    start = SOURCE.index("    async def _async_step_optimization(")
    method = SOURCE[start:SOURCE.index("        grouped_schema: dict[Any, Any] = {}", start)]
    literal = method[method.index("        section_fields = {"):]
    options_map = {
        name: set(re.findall(r"CONF_\w+", body))
        for name, body in re.findall(r'"(\w+)": \{(.*?)\}', literal, re.S)
    }
    module = SOURCE[SOURCE.index("OPTIMIZATION_SECTION_FIELDS: dict"):]
    module = module[:module.index("\ndef _flatten_optimization_sections")]
    setup_map = {
        name: set(re.findall(r"CONF_\w+", body))
        for name, body in re.findall(r'"(\w+)": frozenset\(\{(.*?)\}\)', module, re.S)
    }
    assert setup_map == options_map


def test_amber_options_sections_have_text_for_every_field():
    module = SOURCE[SOURCE.index("AMBER_OPTIONS_SECTIONS: dict"):]
    module = module[:module.index("\ndef _flatten_form_sections")]
    consts = _const_values()
    sections = EN["options"]["step"]["amber_options"]["sections"]
    found = re.findall(r'"(\w+)": frozenset\(\{(.*?)\}\)', module, re.S)
    assert {name for name, _ in found} == set(sections)
    for name, body in found:
        fields = {consts[c] for c in re.findall(r"CONF_\w+", body)}
        assert fields == set(sections[name]["data"]) == set(sections[name]["data_description"])


def test_backup_v2x_fields_are_optional_and_grouped_on_their_own():
    """Sites without a backup source must not see V2X fields as required."""
    backup_fields = {
        "CONF_OPTIMIZATION_BACKUP_ENERGY_WH",
        "CONF_OPTIMIZATION_BACKUP_ENERGY_MAX_POWER_W",
        "CONF_OPTIMIZATION_BACKUP_ENERGY_START",
        "CONF_OPTIMIZATION_BACKUP_ENERGY_END",
    }
    for name in backup_fields:
        assert not re.search(rf"vol\.Required\(\s*{name},", SOURCE), name
    consts = _const_values()
    sections = _module_helpers()["OPTIMIZATION_SECTION_FIELDS"]
    assert set(sections["backup_v2x"]) == {consts[name] for name in backup_fields}
    for step in (
        EN["config"]["step"]["ml_options"],
        EN["options"]["step"]["optimization"],
    ):
        text = step["sections"]["backup_v2x"]
        assert set(text["data"]) == set(sections["backup_v2x"])
        assert "0" in text["description"]
