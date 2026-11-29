"""Battery goal is one three-way choice in the config and options flows.

Standard is a real optimizer mode (the default objective), stored as both
Profit Max and Cost Neutral off. The forms must offer it explicitly instead of
two independent checkboxes.
"""

import json
from pathlib import Path
from typing import Any

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "power_sync"
CONFIG_FLOW = COMPONENT / "config_flow.py"


def _helpers():
    from tests.conftest import load_power_sync_submodule

    module = load_power_sync_submodule("battery_goal")
    return {
        "_battery_goal_flags": module.battery_goal_flags,
        "_battery_goal_from_flags": module.battery_goal_from_flags,
    }


def test_goal_select_maps_to_mutually_exclusive_flags():
    ns = _helpers()
    flags = ns["_battery_goal_flags"]
    assert flags({"battery_goal": "standard"}) == (False, False)
    assert flags({"battery_goal": "profit_max"}) == (True, False)
    assert flags({"battery_goal": "cost_neutral"}) == (False, True)
    # The select wins over stale boolean values merged from the live snapshot.
    assert flags({
        "battery_goal": "standard",
        "profit_max_enabled": True,
        "cost_neutral_enabled": True,
    }) == (False, False)
    # Legacy boolean input keeps working; Cost Neutral takes precedence.
    assert flags({"profit_max_enabled": True}) == (True, False)
    assert flags({"profit_max_enabled": True, "cost_neutral_enabled": True}) == (
        False,
        True,
    )
    assert flags({}) == (False, False)


def test_goal_default_reflects_stored_flags():
    from_flags = _helpers()["_battery_goal_from_flags"]
    assert from_flags(False, False) == "standard"
    assert from_flags(True, False) == "profit_max"
    assert from_flags(False, True) == "cost_neutral"
    assert from_flags(True, True) == "cost_neutral"


def test_forms_render_goal_select_not_two_checkboxes():
    source = CONFIG_FLOW.read_text()
    assert "CONF_PROFIT_MAX_ENABLED,\n                default=False,\n            ): BooleanSelector()" not in source
    assert "CONF_PROFIT_MAX_ENABLED,\n                    default=bool(current_profit_max_enabled),\n                ): BooleanSelector()" not in source
    assert source.count("): _battery_goal_selector(),") == 2
    # The options-flow section owns both stored flags through the select.
    assert "if CONF_BATTERY_GOAL in visible_fields:" in source


def test_goal_select_strings_exist_on_every_form():
    for path in (COMPONENT / "strings.json", COMPONENT / "translations" / "en.json"):
        data = json.loads(path.read_text())
        options = data["selector"]["battery_goal"]["options"]
        assert set(options) == {"standard", "profit_max", "cost_neutral"}
        steps = [
            data["config"]["step"]["ml_options"],
            data["options"]["step"]["optimization"],
            data["options"]["step"]["optimization"]["sections"]["core_goals"],
        ]
        for step in steps:
            assert step["data"]["battery_goal"] == "Battery goal"
            assert "Standard" in step["data_description"]["battery_goal"]
