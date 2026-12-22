"""Solplanet setup must explicitly capture its own battery ratings."""

import ast
import asyncio
import math
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from conftest import load_power_sync_submodule, load_real_power_sync_const


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "custom_components/power_sync/config_flow.py"


class Marker:
    def __init__(self, schema, **kwargs):
        self.schema = schema
        self.default = kwargs.get("default")


def setup_flow():
    tree = ast.parse(SOURCE.read_text())
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef)
               and node.name == "PowerSyncConfigFlow")
    method = next(node for node in cls.body if isinstance(node, ast.AsyncFunctionDef)
                  and node.name == "async_step_ml_options")
    helper = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                  and node.name == "_solplanet_setup_battery_specs")
    group = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                 and node.name == "_group_optimization_schema")
    sections = next(node for node in tree.body if isinstance(node, ast.AnnAssign)
                    and isinstance(node.target, ast.Name)
                    and node.target.id == "OPTIMIZATION_SECTION_FIELDS")
    flatten = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                   and node.name == "_flatten_optimization_sections")
    const = load_real_power_sync_const()
    namespace = {name: getattr(const, name) for name in dir(const) if name.isupper()}
    for node in ast.walk(method):
        if isinstance(node, ast.Name) and node.id.isupper() and node.id not in namespace:
            namespace[node.id] = node.id
    selector = MagicMock()
    namespace.update(
        Any=object,
        FlowResult=dict,
        math=math,
        vol=SimpleNamespace(Required=Marker, Optional=Marker, Schema=lambda value: value),
        NumberSelector=selector, NumberSelectorConfig=selector, NumberSelectorMode=selector,
        BooleanSelector=selector, SelectSelector=selector, SelectSelectorConfig=selector,
        SelectSelectorMode=selector, SelectOptionDict=selector, EntitySelector=selector,
        EntitySelectorConfig=selector, TextSelector=selector, TextSelectorConfig=selector,
        TextSelectorType=selector, TimeSelector=selector, TimeSelectorConfig=selector,
        _default_optimizer_specs_for=lambda _: (51200, 5000, 5000),
        section=lambda schema, options: SimpleNamespace(schema=schema, options=options),
        _optimization_provider_options_for_battery=lambda _: {},
        normalize_grid_charge_blackout_windows=lambda value: value,
        _battery_goal_selector=selector,
        _normalize_optional_entity=lambda value: value,
        _form_kwh_to_wh=lambda value, default: round(float(value or default) * 1000),
        _form_kw_to_w=lambda value, default: round(float(value or default) * 1000),
        _form_optional_kw_to_w=lambda value: None,
        _form_optional_cents_to_price=lambda value: None,
        _form_nonnegative_cents_to_price=lambda value: float(value or 0) / 100,
        _form_percent_to_ratio=lambda value, default: float(value or default * 100) / 100,
        battery_goal_flags=lambda value: (False, False, False),
        parse_cost_neutral_daily_target=load_power_sync_submodule(
            "optimization.cost_neutral"
        ).parse_cost_neutral_daily_target,
    )
    module = ast.fix_missing_locations(ast.Module(
        body=[helper, sections, flatten, group, method], type_ignores=[]
    ))
    exec(compile(module, str(SOURCE), "exec"), namespace)

    async def next_step():
        return {"type": "form", "step_id": "battery_connection_profile_setup"}

    owner = SimpleNamespace(
        _selected_battery_system="solplanet",
        _selected_electricity_provider="localvolts",
        _tesla_electric_data={},
        _selector_unit=lambda _: "$",
        async_show_form=lambda **kwargs: {"type": "form", **kwargs},
        async_step_battery_connection_profile_setup=next_step,
    )
    owner.async_step_ml_options = namespace["async_step_ml_options"].__get__(owner)
    return owner, namespace


KEYS = (
    "optimization_battery_capacity_wh",
    "optimization_max_charge_w",
    "optimization_max_discharge_w",
)


def test_solplanet_setup_fields_are_required_without_guessed_defaults():
    owner, _ = setup_flow()
    result = asyncio.run(owner.async_step_ml_options())
    markers = {key.schema: key for key in result["data_schema"]}
    assert all(markers[key].default is None for key in KEYS)


@pytest.mark.parametrize("bad", [None, 0, -1, float("nan"), float("inf"), True, "bad", 201])
def test_invalid_battery_spec_cannot_advance(bad):
    owner, _ = setup_flow()
    result = asyncio.run(owner.async_step_ml_options({
        KEYS[0]: bad, KEYS[1]: 3, KEYS[2]: 4,
    }))
    assert result["step_id"] == "ml_options"
    assert result["errors"]["base"] == "solplanet_battery_specs_required"


def test_native_optimizer_path_saves_explicit_specs_in_standard_units():
    owner, _ = setup_flow()
    result = asyncio.run(owner.async_step_ml_options({
        "optimization_provider": "native",
        "battery_forecast_inputs": {KEYS[0]: 13.5, KEYS[1]: 3.2, KEYS[2]: 4.5},
    }))
    assert result["step_id"] == "battery_connection_profile_setup"
    assert {key: owner._ml_options[key] for key in KEYS} == {
        KEYS[0]: 13500, KEYS[1]: 3200, KEYS[2]: 4500,
    }


def test_smart_optimizer_path_saves_explicit_specs_in_standard_units():
    owner, namespace = setup_flow()
    result = asyncio.run(owner.async_step_ml_options({
        "optimization_provider": namespace["OPT_PROVIDER_POWERSYNC"],
        KEYS[0]: 10.2, KEYS[1]: 2.5, KEYS[2]: 3.1,
    }))
    assert result["step_id"] == "battery_connection_profile_setup"
    assert [owner._ml_options[key] for key in KEYS] == [10200, 2500, 3100]


def test_other_battery_setup_keeps_existing_suggested_defaults():
    owner, _ = setup_flow()
    owner._selected_battery_system = "goodwe"
    result = asyncio.run(owner.async_step_ml_options())
    sections = {key.schema: value for key, value in result["data_schema"].items()}
    fields = {key.schema: key for key in sections["battery_forecast_inputs"].schema}
    assert [fields[key].default for key in KEYS] == [51.2, 5, 5]


@pytest.mark.parametrize("key,value", [(KEYS[1], 0), (KEYS[2], 50.1)])
def test_invalid_power_limits_are_rejected(key, value):
    owner, _ = setup_flow()
    values = {KEYS[0]: 13.5, KEYS[1]: 3.2, KEYS[2]: 4.5}
    values[key] = value
    result = asyncio.run(owner.async_step_ml_options(values))
    assert result["errors"]["base"] == "solplanet_battery_specs_required"


@pytest.mark.parametrize("declined", [True, False])
def test_declining_tesla_electric_control_survives_the_optimiser_form(declined):
    owner, namespace = setup_flow()
    owner._selected_battery_system = "tesla"
    owner._tesla_electric_data = {"monitoring_mode": declined}
    result = asyncio.run(owner.async_step_ml_options())
    fields = {}
    for key, value in result["data_schema"].items():
        fields.update(value.schema if hasattr(value, "options") else {key: value})
    defaults = {key.schema: key.default for key in fields}
    assert defaults["monitoring_mode"] is declined

    # Submitting the form unchanged keeps the choice; turning it off is deliberate.
    form = {"optimization_provider": namespace["OPT_PROVIDER_POWERSYNC"]}
    asyncio.run(owner.async_step_ml_options({**form, "monitoring_mode": defaults["monitoring_mode"]}))
    assert owner._ml_options["monitoring_mode"] is declined
    asyncio.run(owner.async_step_ml_options({**form, "monitoring_mode": False}))
    assert owner._ml_options["monitoring_mode"] is False
