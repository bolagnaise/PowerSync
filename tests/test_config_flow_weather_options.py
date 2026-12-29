"""Regression tests for weather options config-flow schema."""

from __future__ import annotations

import ast
import math
import asyncio
from datetime import datetime
import json
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import voluptuous as vol

from conftest import load_power_sync_submodule, load_real_power_sync_const


ROOT = Path(__file__).resolve().parent.parent
CONFIG_FLOW_PATH = ROOT / "custom_components" / "power_sync" / "config_flow.py"
INIT_PATH = ROOT / "custom_components" / "power_sync" / "__init__.py"
CONST_PATH = ROOT / "custom_components" / "power_sync" / "const.py"
SENSOR_PATH = ROOT / "custom_components" / "power_sync" / "sensor.py"
STRINGS_PATH = ROOT / "custom_components" / "power_sync" / "strings.json"
TRANSLATIONS_PATH = ROOT / "custom_components" / "power_sync" / "translations" / "en.json"

CONFIG_OPTION_TEXT_STEP_PAIRS = (
    ("provider_selection", "pricing"),
    ("ml_options", "optimization"),
    ("sungrow", "sungrow_connection"),
    ("sungrow", "init_sungrow"),
    ("foxess_connection", "init_foxess"),
    ("foxess_entity", "init_foxess"),
    ("foxess_tcp", "foxess_connection_options"),
    ("foxess_serial", "foxess_connection_options"),
    ("foxess_entity", "foxess_connection_options"),
    ("foxess_tcp", "init_foxess"),
    ("foxess_serial", "init_foxess"),
    ("goodwe_connection", "goodwe_connection_options"),
    ("goodwe_connection", "init_goodwe"),
    ("esy_sunhome", "esy_sunhome_connection"),
    ("saj_h2_battery", "saj_h2_connection"),
    ("fronius_reserva_battery", "fronius_reserva_connection"),
    ("neovolt_battery", "neovolt_connection"),
    ("sigenergy_credentials", "sigenergy_connection"),
    ("sigenergy_station", "sigenergy_connection"),
    ("sigenergy_modbus", "sigenergy_connection"),
    ("sigenergy_dc_curtailment", "sigenergy_connection"),
    ("sigenergy_credentials", "init_sigenergy"),
    ("sigenergy_station", "init_sigenergy"),
    ("sigenergy_modbus", "init_sigenergy"),
    ("sigenergy_dc_curtailment", "init_sigenergy"),
    ("tesla_provider", "tesla_connection"),
    ("site_selection", "tesla_connection"),
    ("tesla_ev_teslemetry_token", "options_tesla_ev_token"),
    ("teslemetry", "teslemetry_token"),
    ("powersync", "powersync_token"),
    ("weather_setup", "weather_options"),
    ("demand_charges", "demand_charge_options"),
    ("curtailment_setup", "curtailment_options"),
    ("sigenergy_dc_curtailment", "curtailment_options"),
    ("weather_setup", "curtailment_options"),
    ("inverter_brand_setup", "inverter_brand"),
    ("inverter_config_setup", "inverter_config"),
    ("solax_battery", "solax_battery_options"),
    ("flow_power_setup", "flow_power_options"),
    ("flow_power_site", "flow_power_site_options"),
    ("flow_power_tariff", "flow_power_options"),
    ("agl", "agl_options"),
    ("amber", "flow_power_amber_token"),
    ("localvolts", "localvolts_options"),
    ("epex", "epex_options"),
    ("octopus", "octopus_options"),
    ("octopus_saving_sessions", "octopus_saving_sessions_options"),
    ("custom_tariff", "custom_tariff_options"),
    ("tariff_season", "tariff_season_options"),
    ("tariff_period", "tariff_period_options"),
    ("nz_retailer", "nz_options"),
    ("nz_rates", "nz_options"),
    ("globird_plan", "globird_options"),
    ("aemo_config", "globird_options"),
    ("amber_site_selection", "amber_options"),
    ("site_selection", "amber_options"),
    ("amber_settings", "amber_options"),
    ("curtailment_setup", "amber_options"),
    ("inverter_brand_setup", "amber_options"),
    ("inverter_config_setup", "amber_options"),
)


def _module_tree() -> ast.Module:
    return ast.parse(CONFIG_FLOW_PATH.read_text())


def _top_level_function(name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    for node in _module_tree().body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"Function {name} not found")


def _run_top_level_function(name: str):
    """Load one pure config-flow helper without importing Home Assistant."""
    namespace = {"Any": object, "math": math}
    module = ast.Module(body=[_top_level_function(name)], type_ignores=[])
    exec(compile(module, str(CONFIG_FLOW_PATH), "exec"), namespace)
    return namespace[name]


def test_new_optimizer_units_are_unambiguous_at_boundary_values():
    cents_to_price = _run_top_level_function(
        "_form_nonnegative_cents_to_price"
    )
    price_to_cents = _run_top_level_function(
        "_stored_normalized_price_to_cents"
    )
    wh_to_kwh = _run_top_level_function("_stored_wh_to_kwh")

    assert cents_to_price(0.5) == 0.005
    assert cents_to_price(250) == 2.5
    assert price_to_cents(0.005) == 0.5
    assert price_to_cents(2.5) == 250
    assert wh_to_kwh(1000, 0) == 1.0


def _config_flow_method(name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    for node in _module_tree().body:
        if isinstance(node, ast.ClassDef) and node.name == "PowerSyncConfigFlow":
            for item in node.body:
                if (
                    isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and item.name == name
                ):
                    return item
    raise AssertionError(f"PowerSyncConfigFlow.{name} not found")


def _options_flow_method(
    name: str, *, implementation: bool = True
) -> ast.FunctionDef | ast.AsyncFunctionDef:
    # Existing optimizer regression checks target the implementation body; the
    # public handler is now a four-section menu/dispatcher.
    lookup_name = (
        "_async_step_optimization"
        if implementation and name == "async_step_optimization"
        else name
    )
    for node in _module_tree().body:
        if isinstance(node, ast.ClassDef) and node.name == "PowerSyncOptionsFlow":
            for item in node.body:
                if (
                    isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and item.name == lookup_name
                ):
                    return item
    raise AssertionError(f"PowerSyncOptionsFlow.{name} not found")


@pytest.mark.parametrize("provider", ["other", "tou_only"])
@pytest.mark.parametrize("tariff_type", ["flat", "tou"])
@pytest.mark.parametrize("old_provider_location", ["data", "options"])
def test_custom_pricing_switch_persists_provider_with_tariff(
    provider, tariff_type, old_provider_location,
):
    """A saved custom tariff must stop selecting the former dynamic provider."""
    namespace = {}
    for node in ast.parse(CONST_PATH.read_text()).body:
        if isinstance(node, ast.Assign):
            try:
                value = ast.literal_eval(node.value)
            except (ValueError, TypeError):
                continue
            for target in node.targets:
                if isinstance(target, ast.Name):
                    namespace[target.id] = value

    selector = lambda *args, **kwargs: kwargs
    namespace.update(
        CUSTOM_TOU_PROVIDER_OPTIONS=("agl", "globird", "aemo_vpp", "other", "tou_only"),
        normalize_currency=lambda value, fallback: value or fallback,
        convert_custom_tariff_to_schedule=lambda tariff, **kwargs: tariff,
        normalize_demand_charge_days=lambda value: value,
        normalize_demand_charge_billing_day=lambda value: value,
        _LOGGER=SimpleNamespace(info=lambda *args: None),
        vol=SimpleNamespace(
            Required=lambda name, **kwargs: name,
            Optional=lambda name, **kwargs: name,
            Schema=lambda fields: fields,
        ),
        NumberSelector=selector, NumberSelectorConfig=selector,
        TextSelector=selector, TextSelectorConfig=selector,
        SelectSelector=selector, SelectSelectorConfig=selector,
        BooleanSelector=selector, SelectOptionDict=selector,
        NumberSelectorMode=SimpleNamespace(BOX="box"),
        TextSelectorType=SimpleNamespace(TEXT="text"),
        SelectSelectorMode=SimpleNamespace(DROPDOWN="dropdown"),
    )

    class _Imports(ast.NodeTransformer):
        def visit_ImportFrom(self, node):
            # The two relative tariff imports use the injected boundaries above.
            return None if node.level else node

    methods = (
        "async_step_pricing", "_async_route_custom_tou_options",
        "async_step_custom_tariff_options", "async_step_tariff_period_options",
        "async_step_demand_charge_options", "_save_custom_tariff",
        "_save_and_finish",
    )
    for name in methods:
        node = _Imports().visit(_options_flow_method(name))
        module = ast.Module(
            body=[ast.ImportFrom(
                module="__future__", names=[ast.alias(name="annotations")], level=0,
            ), node],
            type_ignores=[],
        )
        exec(compile(ast.fix_missing_locations(module), str(CONFIG_FLOW_PATH), "exec"), namespace)

    class _Store:
        tariff = None
        saved = False

        def set_custom_tariff(self, tariff):
            self.tariff = tariff

        def get_custom_tariff(self):
            return None

        async def async_save(self):
            self.saved = True

    store = _Store()

    class _Flow:
        def __init__(self):
            data, options = {}, {"unrelated_option": "preserved"}
            (data if old_provider_location == "data" else options).update(
                electricity_provider="octopus",
            )
            self.config_entry = SimpleNamespace(data=data, options=options)
            self.hass = SimpleNamespace(data={
                "power_sync": {"entry": {"automation_store": store}},
            })

        def _get_option(self, key, default=None):
            return self.config_entry.options.get(
                key, self.config_entry.data.get(key, default),
            )

        def _currency(self):
            return "GBP"

        def _selector_unit(self, *args):
            return "p/kWh"

        def _custom_tariff_periods(self, tariff):
            return []

        def _custom_tariff_seasons(self, tariff):
            return []

        def _build_tariff_from_periods_compat(self, periods):
            return {"currency": "GBP", "periods": periods}

        def _apply_legacy_data_key_removals(self):
            pass

        def async_show_form(self, **kwargs):
            return {"type": "form", **kwargs}

        def async_create_entry(self, **kwargs):
            return {"type": "create_entry", **kwargs}

    for name in methods:
        setattr(_Flow, name, namespace[name])

    async def run():
        flow = _Flow()
        form = await flow.async_step_pricing({"electricity_provider": provider})
        assert form["step_id"] == "custom_tariff_options"
        result = await flow.async_step_custom_tariff_options({
            "tariff_type": tariff_type, "flat_rate": 26.79,
            "offpeak_rate": 7.0, "fit_rate": 5.0,
        })
        if tariff_type == "tou":
            assert result["step_id"] == "tariff_period_options"
            result = await flow.async_step_tariff_period_options({
                "period_start": "06:00", "period_end": "23:00",
                "period_days": "all_days", "import_rate": 26.79,
                "export_rate": 5.0,
            })
        # Older code fell through to the unrelated demand-charge form and
        # finishing it retained Octopus despite having saved the custom tariff.
        if result["type"] == "form":
            assert result["step_id"] == "demand_charge_options"
            result = await flow.async_step_demand_charge_options({})
        assert store.saved and store.tariff["currency"] == "GBP"
        assert result["type"] == "create_entry"
        assert result["data"]["electricity_provider"] == provider
        assert result["data"]["unrelated_option"] == "preserved"
        assert result["data"].get(
            "electricity_provider", flow.config_entry.data.get("electricity_provider"),
        ) != "octopus"

    asyncio.run(run())


def _init_class_method(
    class_name: str, method_name: str
) -> ast.FunctionDef | ast.AsyncFunctionDef:
    tree = ast.parse(INIT_PATH.read_text())
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if (
                    isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and item.name == method_name
                ):
                    return item
    raise AssertionError(f"{class_name}.{method_name} not found")


def _calls_vol_optional_without_default(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    if not (
        isinstance(node.func, ast.Attribute)
        and node.func.attr == "Optional"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "vol"
    ):
        return False
    if not node.args or not isinstance(node.args[0], ast.Name):
        return False
    return node.args[0].id == "CONF_WEATHER_ENTITY" and not any(
        keyword.arg == "default" for keyword in node.keywords
    )


def test_fronius_gen24_storage_keeps_legacy_step_ids_and_routes():
    route = ast.get_source_segment(
        CONFIG_FLOW_PATH.read_text(),
        _config_flow_method("_route_to_battery_setup"),
    )
    create_entry = ast.get_source_segment(
        CONFIG_FLOW_PATH.read_text(),
        _config_flow_method("_create_final_entry"),
    )

    assert route is not None
    assert create_entry is not None
    assert "BATTERY_SYSTEM_FRONIUS_RESERVA" in route
    assert "return await self.async_step_fronius_reserva_battery()" in route
    assert '"_fronius_reserva_data"' in create_entry
    assert ("fronius_reserva_battery", "fronius_reserva_connection") in CONFIG_OPTION_TEXT_STEP_PAIRS


def test_flow_power_happy_hour_end_is_selected_in_setup_and_options():
    """Both config-flow surfaces expose the plan-specific window selector."""
    setup = ast.get_source_segment(
        CONFIG_FLOW_PATH.read_text(),
        _config_flow_method("async_step_flow_power_setup"),
    )
    options = ast.get_source_segment(
        CONFIG_FLOW_PATH.read_text(),
        _options_flow_method("async_step_flow_power_options"),
    )
    options_schema = ast.get_source_segment(
        CONFIG_FLOW_PATH.read_text(),
        _options_flow_method("_flow_power_options_schema"),
    )

    assert setup is not None and options is not None and options_schema is not None
    for method_source in (setup, options_schema):
        assert "CONF_FLOW_POWER_HAPPY_HOUR_END" in method_source
        assert "FLOW_POWER_HAPPY_HOUR_END_OPTIONS" in method_source
        assert "SelectSelector" in method_source
    assert "DEFAULT_FLOW_POWER_HAPPY_HOUR_END" in setup
    assert "resolve_flow_power_happy_hour_end" in options_schema
    assert "self._flow_power_options_schema()" in options


def test_fronius_gen24_storage_strings_are_generic():
    strings = json.loads(STRINGS_PATH.read_text())
    translations = json.loads(TRANSLATIONS_PATH.read_text())

    for payload in (strings, translations):
        config_steps = payload["config"]["step"]
        options_steps = payload["options"]["step"]
        errors = payload["config"]["error"]
        aborts = payload["config"]["abort"]

        assert config_steps["fronius_reserva_battery"]["title"] == "Fronius GEN24 storage connection"
        assert options_steps["fronius_reserva_connection"]["title"] == "Fronius GEN24 storage connection"
        assert "GEN24 BYD or Reserva storage" in config_steps["fronius_reserva_battery"]["description"]
        assert "Fronius GEN24 storage entities" in errors["fronius_reserva_missing_entities"]
        assert "Fronius GEN24 storage entities" in errors["fronius_reserva_connect_failed"]
        assert "GEN24 BYD or Reserva storage" in aborts["fronius_reserva_not_installed"]


def test_fronius_gen24_storage_flow_validates_fronius_modbus_entry():
    source = CONFIG_FLOW_PATH.read_text()
    setup = ast.get_source_segment(source, _config_flow_method("async_step_fronius_reserva_battery"))
    options = ast.get_source_segment(source, _options_flow_method("async_step_fronius_reserva_connection"))

    assert setup is not None
    assert options is not None
    for method_source in (setup, options):
        assert 'async_entries("fronius_modbus")' in method_source
        assert 'async_abort(reason="fronius_reserva_not_installed")' in method_source
        assert "await ctrl.connect()" in method_source
        assert 'errors["base"] = "fronius_reserva_missing_entities"' in method_source
        assert 'errors["base"] = "fronius_reserva_connect_failed"' in method_source


def test_optional_entity_normalizer_treats_none_as_unset():
    function = _top_level_function("_normalize_optional_entity")
    module = ast.Module(body=[function], type_ignores=[])
    ast.fix_missing_locations(module)
    namespace = {"Any": object}
    exec(compile(module, str(CONFIG_FLOW_PATH), "exec"), namespace)

    normalize = namespace["_normalize_optional_entity"]
    assert normalize(None) is None
    assert normalize("") is None
    assert normalize(" None ") is None
    assert normalize(" weather.forecast_home ") == "weather.forecast_home"


def test_neovolt_capacity_parser_accepts_comma_separated_stack_values():
    function = _top_level_function("_parse_neovolt_capacities_kwh")
    module = ast.Module(body=[function], type_ignores=[])
    ast.fix_missing_locations(module)
    namespace = {"Any": object}
    exec(compile(module, str(CONFIG_FLOW_PATH), "exec"), namespace)

    parse = namespace["_parse_neovolt_capacities_kwh"]

    assert parse("20.1, 30.2", 2) == [20.1, 30.2]
    assert parse("20.1 kWh, 30.2 kWh", 2) == [20.1, 30.2]
    assert parse("20.1, 30.2", 1) == [50.3]
    assert parse("20.1", 2) == [20.1, 20.1]


def test_neovolt_capacity_text_preserves_user_stack_values_for_display():
    function = _top_level_function("_normalize_neovolt_capacities_text")
    module = ast.Module(body=[function], type_ignores=[])
    ast.fix_missing_locations(module)
    namespace = {"Any": object}
    exec(compile(module, str(CONFIG_FLOW_PATH), "exec"), namespace)

    normalize = namespace["_normalize_neovolt_capacities_text"]

    assert normalize("20.1, 30.2") == "20.1, 30.2"
    assert normalize("20.1 kWh; 30.2 kWh") == "20.1 kWh, 30.2 kWh"
    assert normalize([20.1, 30.2]) == "20.1, 30.2"
    assert normalize("") == ""


def test_neovolt_options_flow_prefers_preserved_capacity_text():
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_neovolt_connection")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "CONF_NEOVOLT_BATTERY_CAPACITIES_KWH_RAW" in method_source
    assert "_normalize_neovolt_capacities_text" in method_source
    assert (
        "new_data[CONF_NEOVOLT_BATTERY_CAPACITIES_KWH_RAW]"
        in method_source
    )


def test_neovolt_options_flow_returns_updated_options_to_reload_runtime():
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_neovolt_connection")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "new_options = dict(self.config_entry.options)" in method_source
    assert (
        "new_options[CONF_NEOVOLT_SURPLUS_BALANCER_MODE] = str("
        in method_source
    )
    assert "return self.async_create_entry(title=\"\", data=new_options)" in method_source


def test_neovolt_surplus_balancer_help_explains_disabled_single_entry_status():
    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        data = json.loads(path.read_text())
        for section, step_name in (
            ("config", "neovolt_battery"),
            ("options", "neovolt_connection"),
        ):
            description = data[section]["step"][step_name]["data_description"][
                "neovolt_surplus_balancer_mode"
            ]

            assert "multiple selected Neovolt integrations" in description
            assert "Smart Optimization switch does not control it" in description
            assert "Disable" in description


def test_weather_entity_selector_is_conditional_and_has_blank_state():
    method = _options_flow_method("_add_weather_entity_selector")
    source = CONFIG_FLOW_PATH.read_text()
    method_source = ast.get_source_segment(source, method)

    assert any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "_has_weather_entities"
        for node in ast.walk(method)
    )
    assert any(_calls_vol_optional_without_default(node) for node in ast.walk(method))
    assert method_source is not None
    assert "suggested_value" in method_source
    assert "default=current_weather_entity" not in method_source


def test_weather_options_sanitizes_weather_entity_before_storing():
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_weather_options")
    method_source = ast.get_source_segment(source, method)

    assert "CONF_WEATHER_ENTITY: _normalize_optional_entity" in method_source
    assert "default=self._get_option(CONF_WEATHER_ENTITY, None)" not in method_source


def test_weather_options_include_solar_forecast_provider_selector():
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_weather_options")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "CONF_SOLAR_FORECAST_PROVIDER" in method_source
    assert "DEFAULT_SOLAR_FORECAST_PROVIDER" in method_source
    assert "SOLAR_FORECAST_PROVIDERS.items()" in method_source
    assert "SelectSelectorMode.DROPDOWN" in method_source


def test_weather_entity_label_is_translated():
    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        data = json.loads(path.read_text())
        step = data["options"]["step"]["weather_options"]

        assert step["data"]["weather_entity"] == "Home Assistant weather entity"
        assert "Optional" in step["data_description"]["weather_entity"]
        assert step["data"]["solar_forecast_provider"] == "Solar forecast provider"
        assert "falls back" in step["data_description"]["solar_forecast_provider"]


def _solcast_proxy_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "_solcast_proxy_for_options_test",
        ROOT / "custom_components" / "power_sync" / "solcast_proxy.py",
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    # dataclasses resolve string annotations through sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_weather_options_round_trip_display_location_separately_from_forecast():
    step = _options_flow_method("async_step_weather_options")
    namespace = vars(load_real_power_sync_const()).copy()
    namespace.update(
        vol=vol,
        BooleanSelector=lambda: bool,
        TextSelector=lambda config: str,
        TextSelectorConfig=dict,
        TextSelectorType=SimpleNamespace(TEXT="text", PASSWORD="password", URL="url"),
        SelectSelector=lambda config: str,
        SelectSelectorConfig=dict,
        SelectSelectorMode=SimpleNamespace(DROPDOWN="dropdown"),
        SelectOptionDict=dict,
        _normalize_optional_entity=_run_top_level_function("_normalize_optional_entity"),
        normalize_solcast_api_url=_solcast_proxy_module().normalize_solcast_api_url,
        SolcastUrlError=_solcast_proxy_module().SolcastUrlError,
    )
    exec(compile(ast.Module(body=[step], type_ignores=[]), str(CONFIG_FLOW_PATH), "exec"), namespace)
    weather_options = namespace[step.name]
    key = "weather_display_location"
    forecasts = {"weather_location": "4000", "weather_entity": "weather.home"}
    saved = {**forecasts, key: "Old label"}
    flow = SimpleNamespace(
        _from_menu=True,
        _get_option=saved.get,
        _add_weather_entity_selector=lambda schema: schema.update({vol.Optional("weather_entity"): str}),
        _remove_legacy_data_keys=lambda keys: None,
        _save_and_finish=saved.update,
        async_show_form=lambda **kwargs: kwargs,
    )

    schema = asyncio.run(weather_options(flow))["data_schema"]
    label_field = next(field for field in schema.schema if field.schema == key)
    assert label_field.description["suggested_value"] == "Old label"
    assert key not in schema({})
    asyncio.run(weather_options(flow, schema({**forecasts, key: "  My place  "})))
    assert saved[key] == "My place"
    assert {name: saved[name] for name in forecasts} == forecasts

    for cleared in ({key: " "}, {}):
        saved[key] = "My place"
        asyncio.run(weather_options(flow, schema({**forecasts, **cleared})))
        assert saved[key] == ""

    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        step = json.loads(path.read_text())["options"]["step"]["weather_options"]
        assert step["data"][key] == "Weather display location"
        assert step["data_description"][key]


def test_weather_options_validate_and_normalize_solcast_proxy_url():
    step = _options_flow_method("async_step_weather_options")
    namespace = vars(load_real_power_sync_const()).copy()
    proxy = _solcast_proxy_module()
    namespace.update(
        vol=vol,
        BooleanSelector=lambda: bool,
        TextSelector=lambda config: str,
        TextSelectorConfig=dict,
        TextSelectorType=SimpleNamespace(TEXT="text", PASSWORD="password", URL="url"),
        SelectSelector=lambda config: str,
        SelectSelectorConfig=dict,
        SelectSelectorMode=SimpleNamespace(DROPDOWN="dropdown"),
        SelectOptionDict=dict,
        _normalize_optional_entity=_run_top_level_function("_normalize_optional_entity"),
        normalize_solcast_api_url=proxy.normalize_solcast_api_url,
        SolcastUrlError=proxy.SolcastUrlError,
    )
    exec(compile(ast.Module(body=[step], type_ignores=[]), str(CONFIG_FLOW_PATH), "exec"), namespace)
    weather_options = namespace[step.name]
    saved: dict = {}
    shown: list[dict] = []
    flow = SimpleNamespace(
        _from_menu=True,
        _get_option=lambda key, default=None: saved.get(key, default),
        _add_weather_entity_selector=lambda schema: None,
        _remove_legacy_data_keys=lambda keys: None,
        _save_and_finish=saved.update,
        async_show_form=lambda **kwargs: shown.append(kwargs) or kwargs,
    )

    result = asyncio.run(weather_options(flow, {"solcast_api_url": "ftp://proxy"}))
    assert result["errors"] == {"solcast_api_url": "invalid_solcast_api_url"}
    assert saved == {}
    url_field = next(field for field in result["data_schema"].schema if field.schema == "solcast_api_url")
    assert url_field.description["suggested_value"] == "ftp://proxy"

    asyncio.run(weather_options(flow, {"solcast_api_url": "proxy.example.workers.dev/", "solcast_verify_ssl": False}))
    assert saved["solcast_api_url"] == "https://proxy.example.workers.dev"
    assert saved["solcast_verify_ssl"] is False

    asyncio.run(weather_options(flow, {"solcast_api_url": "https://api.solcast.com.au/"}))
    assert saved["solcast_api_url"] == ""
    assert saved["solcast_verify_ssl"] is True

    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        data = json.loads(path.read_text())
        step_text = data["options"]["step"]["weather_options"]
        assert step_text["data"]["solcast_api_url"]
        assert "proxy" in step_text["data_description"]["solcast_api_url"]
        assert step_text["data"]["solcast_verify_ssl"]
        assert data["options"]["error"]["invalid_solcast_api_url"]


def test_ev_charging_options_include_fallback_generic_soc_sensor():
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_ev_charging")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "CONF_GENERIC_CHARGER_SOC_ENTITY" in method_source
    assert "CONF_GENERIC_CHARGER_SOC_ENTITY_2" in method_source
    assert method_source.index("CONF_GENERIC_CHARGER_SOC_ENTITY") < method_source.index(
        "CONF_GENERIC_CHARGER_SOC_ENTITY_2"
    )


def test_ev_charging_options_validate_and_save_tesla_ble_vehicle_mapping():
    source = CONFIG_FLOW_PATH.read_text()
    form_source = ast.get_source_segment(
        source, _options_flow_method("async_step_ev_charging")
    )
    save_source = ast.get_source_segment(
        source, _options_flow_method("_save_ev_options")
    )

    assert form_source is not None
    assert save_source is not None
    assert "CONF_TESLA_BLE_VEHICLE_MAPPING" in form_source
    assert "parse_tesla_ble_vehicle_mapping" in form_source
    assert "configured_ble_prefixes" in form_source
    assert '"invalid_tesla_ble_vehicle_mapping"' in form_source
    assert "final_data[CONF_TESLA_BLE_VEHICLE_MAPPING]" in save_source


def test_ev_charging_options_preserve_invalid_submitted_mapping():
    source = CONFIG_FLOW_PATH.read_text()
    form_source = ast.get_source_segment(
        source, _options_flow_method("async_step_ev_charging")
    )

    assert form_source is not None
    assert "current_tesla_ble_vehicle_mapping" in form_source
    assert "user_input.get(CONF_TESLA_BLE_VEHICLE_MAPPING" in form_source
    assert "default=current_tesla_ble_vehicle_mapping" in form_source


def test_ev_charging_tesla_ble_vehicle_mapping_is_translated():
    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        payload = json.loads(path.read_text())
        assert "invalid_tesla_ble_vehicle_mapping" in payload["options"]["error"]
        step = payload["options"]["step"]["ev_charging"]["sections"]["tesla_esphome_ble"]
        assert step["data"]["tesla_ble_vehicle_mapping"] == (
            "Tesla VIN to BLE bridge mapping"
        )
        assert "VIN=prefix" in step["data_description"][
            "tesla_ble_vehicle_mapping"
        ]


def test_ev_charging_save_preserves_fallback_generic_soc_sensor():
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("_save_ev_options")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "CONF_GENERIC_CHARGER_SOC_ENTITY_2" in method_source
    assert "final_data[CONF_GENERIC_CHARGER_SOC_ENTITY_2]" in method_source


@pytest.mark.parametrize("associated_installation", ["installation-b", None])
def test_zaptec_options_bind_the_selected_chargers_installation(monkeypatch, associated_installation):
    """Installation list ordering cannot determine the selected charger's site."""
    constants = load_real_power_sync_const()
    zaptec_api = load_power_sync_submodule("zaptec_api")
    client = SimpleNamespace(
        test_connection=AsyncMock(return_value=(True, "Connected")),
        get_chargers=AsyncMock(return_value=[
            {"Id": "charger-b", "InstallationId": associated_installation},
            {"Id": "charger-a", "InstallationId": "installation-a"},
        ]),
        get_installations=AsyncMock(return_value=[
            {"Id": "installation-a"}, {"Id": "installation-b"},
        ]),
        close=AsyncMock(),
    )
    monkeypatch.setattr(zaptec_api, "ZaptecCloudClient", lambda *_: client)
    namespace = {
        **{name: value for name, value in vars(constants).items() if name.isupper()},
        "__package__": zaptec_api.__package__,
        "Any": object,
        "FlowResult": dict,
        "_LOGGER": SimpleNamespace(error=lambda *_: None),
        "vol": SimpleNamespace(Required=lambda key, **_: key, Schema=dict),
        "TextSelector": lambda config: config,
        "TextSelectorConfig": dict,
        "TextSelectorType": SimpleNamespace(TEXT="text", PASSWORD="password"),
    }
    module = ast.Module(body=[_options_flow_method("async_step_zaptec_cloud_options")], type_ignores=[])
    exec(compile(module, str(CONFIG_FLOW_PATH), "exec"), namespace)
    flow = SimpleNamespace(
        _get_option=lambda key, default: default,
        _save_ev_options=lambda data: {"saved": data},
        async_show_form=lambda **kwargs: kwargs,
    )
    result = asyncio.run(namespace["async_step_zaptec_cloud_options"](
        flow, {"zaptec_username": "user@example.invalid", "zaptec_password": "unused"},
    ))

    if associated_installation:
        assert result["saved"]["zaptec_charger_id"] == "charger-b"
        assert result["saved"]["zaptec_installation_id_cloud"] == associated_installation
    else:
        assert "saved" not in result
        assert result["errors"] == {"base": "zaptec_installation_unavailable"}
    client.get_chargers.assert_awaited_once()
    client.get_installations.assert_not_awaited()
    client.close.assert_awaited_once()


def test_ev_charging_generic_capacity_round_trip_and_clear():
    """Anonymous chargers expose one optional, clearable capacity fallback."""
    source = CONFIG_FLOW_PATH.read_text()
    form = ast.get_source_segment(source, _options_flow_method("async_step_ev_charging"))
    save = ast.get_source_segment(source, _options_flow_method("_save_ev_options"))

    assert form is not None
    assert save is not None
    assert "CONF_GENERIC_CHARGER_BATTERY_CAPACITY_KWH" in form
    assert "min=1.0" in form
    assert "max=250.0" in form
    assert "step=0.1" in form
    assert "final_data.pop(CONF_GENERIC_CHARGER_BATTERY_CAPACITY_KWH, None)" in save
    assert "float(\n                generic_capacity\n            )" in save


def test_ev_charging_generic_capacity_has_no_null_selector_default():
    """Optional number selectors must omit absent values instead of validating None."""
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_ev_charging")
    capacity_marker = next(
        node
        for node in ast.walk(method)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "vol"
        and node.func.attr == "Optional"
        and node.args
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id == "CONF_GENERIC_CHARGER_BATTERY_CAPACITY_KWH"
    )

    assert all(keyword.arg != "default" for keyword in capacity_marker.keywords)
    assert any(keyword.arg == "description" for keyword in capacity_marker.keywords)
    marker_source = ast.get_source_segment(source, capacity_marker)
    assert marker_source is not None
    assert '"suggested_value": current_generic_capacity' in marker_source
    assert "current_generic_capacity is not None" in marker_source


def test_ev_charging_save_allows_clearing_generic_charger_entities():
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("_save_ev_options")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    for key in (
        "CONF_GENERIC_CHARGER_SWITCH_ENTITY",
        "CONF_GENERIC_CHARGER_AMPS_ENTITY",
        "CONF_GENERIC_CHARGER_STATUS_ENTITY",
        "CONF_GENERIC_CHARGER_POWER_ENTITY",
        "CONF_GENERIC_CHARGER_SOC_ENTITY",
        "CONF_GENERIC_CHARGER_SOC_ENTITY_2",
    ):
        assert f"final_data[{key}] = ev_input.get(" in method_source
    for stale_guard in (
        "if generic_switch:",
        "if generic_amps:",
        "if generic_status:",
        "if generic_power:",
        "if generic_soc:",
        "if generic_soc_2:",
    ):
        assert stale_guard not in method_source


def test_ev_charging_generic_entity_fields_are_clearable_in_form_schema():
    """Saved optional entities must be suggestions, not injected defaults."""
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_ev_charging")
    entity_keys = {
        "CONF_GENERIC_CHARGER_SWITCH_ENTITY",
        "CONF_GENERIC_CHARGER_AMPS_ENTITY",
        "CONF_GENERIC_CHARGER_STATUS_ENTITY",
        "CONF_GENERIC_CHARGER_POWER_ENTITY",
        "CONF_GENERIC_CHARGER_SOC_ENTITY",
        "CONF_GENERIC_CHARGER_SOC_ENTITY_2",
    }
    markers = {
        node.args[0].id: node
        for node in ast.walk(method)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "vol"
        and node.func.attr == "Optional"
        and node.args
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id in entity_keys
    }

    assert markers.keys() == entity_keys
    for key, marker in markers.items():
        assert all(keyword.arg != "default" for keyword in marker.keywords), key
        marker_source = ast.get_source_segment(source, marker)
        assert marker_source is not None
        assert '"suggested_value"' in marker_source, key



def _ev_charging_text(payload: dict) -> dict:
    """Return the EV charging step text with section fields merged in."""
    step = payload["options"]["step"]["ev_charging"]
    merged = {"data": dict(step["data"]), "data_description": dict(step["data_description"])}
    for section_text in step.get("sections", {}).values():
        merged["data"].update(section_text["data"])
        merged["data_description"].update(section_text.get("data_description", {}))
    return merged


def test_ev_charging_fallback_generic_soc_sensor_is_translated():
    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        data = json.loads(path.read_text())
        for step_name in ("ev_charging",):
            step = _ev_charging_text(data)

            assert (
                step["data"]["generic_charger_soc_entity_2"]
                == "Fallback EV battery SoC sensor"
            )
            assert (
                step["data"]["generic_charger_power_entity"]
                == "EV charging power sensor"
            )
            assert "measured EV charging power" in step["data_description"][
                "generic_charger_power_entity"
            ]
            assert "primary SoC sensor" in step["data_description"][
                "generic_charger_soc_entity_2"
            ]
            assert (
                step["data"]["generic_charger_battery_capacity_kwh"]
                == "Usable EV battery capacity"
            )
            assert "estimated 60 kWh" in step["data_description"][
                "generic_charger_battery_capacity_kwh"
            ]


def test_ev_charging_sigenergy_charger_fields_are_translated():
    sigenergy_keys = (
        "sigenergy_charger_enabled",
        "sigenergy_charger_type",
        "sigenergy_charger_host",
        "sigenergy_charger_port",
        "sigenergy_charger_slave_id",
        "sigenergy_charger_charge_power_limit_entity",
        "sigenergy_charger_discharge_power_limit_entity",
    )

    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        data = json.loads(path.read_text())
        for step_name in ("ev_charging",):
            step = _ev_charging_text(data)

            for key in sigenergy_keys:
                assert key in step["data"], f"{path.name}: {step_name}.data.{key}"
                assert key in step["data_description"], (
                    f"{path.name}: {step_name}.data_description.{key}"
                )
            assert step["data"]["sigenergy_charger_enabled"] == (
                "Enable Sigenergy EV charger"
            )
            assert "EVAC/EVDC" in step["data_description"][
                "sigenergy_charger_enabled"
            ]


def test_ev_charging_sigenergy_charger_slave_id_allows_247():
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_ev_charging")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "CONF_SIGENERGY_CHARGER_SLAVE_ID" in method_source
    assert "min=1, max=247, step=1" in method_source


def test_vehicle_config_creation_preserves_sigenergy_fields():
    source = INIT_PATH.read_text()
    method = _init_class_method("VehicleChargingConfigView", "post")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    for key in (
        "sigenergy_charger_host",
        "sigenergy_charger_port",
        "sigenergy_charger_slave_id",
        "sigenergy_charger_type",
        "sigenergy_charger_charge_power_limit_entity",
        "sigenergy_charger_discharge_power_limit_entity",
    ):
        assert key in method_source


def test_globird_initial_flow_warns_tesla_users_about_tariff_baseline():
    source = CONFIG_FLOW_PATH.read_text()
    method = _config_flow_method("async_step_aemo_config")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "Tesla Powerwall users only" in method_source
    assert "restart Home Assistant or reload PowerSync" in method_source
    assert "Other battery systems, including" in method_source
    assert "Sigenergy and FoxESS cloud" in method_source
    assert "configure the Globird/TOU custom tariff in" in method_source
    assert '"threshold_hint": threshold_hint' in method_source


def test_globird_options_flow_warns_tesla_users_about_tariff_baseline():
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_globird_options")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "Tesla Powerwall detected" in method_source
    assert "FOUR4FREE automatic reads the tariff" in method_source
    assert "already stored on your Powerwall" in method_source
    assert "restart Home Assistant or reload" in method_source
    assert "PowerSync so the scheduler" in method_source
    assert "complete account tariff schedule" in method_source
    assert "choose manual/custom" in method_source
    assert "GloBird Welcome Pack" in method_source
    assert "feed-in tariff here" in method_source
    assert "your ZeroHero plan here" in method_source


def test_globird_initial_setup_routes_through_plan_selection():
    source = CONFIG_FLOW_PATH.read_text()
    provider_method = _config_flow_method("async_step_provider_selection")
    provider_source = ast.get_source_segment(source, provider_method)
    plan_method = _config_flow_method("async_step_globird_plan")
    plan_source = ast.get_source_segment(source, plan_method)

    assert provider_source is not None
    assert 'provider == "globird"' in provider_source
    assert "return await self.async_step_globird_plan()" in provider_source
    assert plan_source is not None
    assert "GLOBIRD_PLAN_NOT_ZEROHERO" in plan_source
    assert "GLOBIRD_PLAN_ZEROHERO_CUSTOM" in plan_source
    assert "CONF_GLOBIRD_ZEROHERO_IMPORT_LIMIT_KW" in plan_source


def test_globird_options_flow_has_plan_schema_helper():
    source = CONFIG_FLOW_PATH.read_text()
    helper = _options_flow_method("_globird_plan_schema")
    helper_source = ast.get_source_segment(source, helper)
    method = _options_flow_method("async_step_globird_options")
    method_source = ast.get_source_segment(source, method)

    assert helper_source is not None
    assert "_build_globird_plan_schema" in helper_source
    assert "rate_unit=self._selector_unit()" in helper_source
    assert "currency_unit=self._currency()" in helper_source
    assert method_source is not None
    assert "self._globird_plan_schema(current_globird_settings).schema" in method_source


def test_other_custom_tou_options_route_directly_to_custom_tariff():
    source = CONFIG_FLOW_PATH.read_text()
    route_helper = ast.get_source_segment(
        source,
        _options_flow_method("_async_route_custom_tou_options"),
    )
    pricing_step = ast.get_source_segment(
        source,
        _options_flow_method("async_step_pricing"),
    )
    provider_router = ast.get_source_segment(
        source,
        _options_flow_method("_async_route_to_provider_options"),
    )

    assert route_helper is not None
    assert 'provider in ("other", "tou_only")' in route_helper
    assert "return await self.async_step_custom_tariff_options()" in route_helper
    assert "return await self.async_step_globird_options()" in route_helper

    assert pricing_step is not None
    assert "return await self._async_route_custom_tou_options(provider)" in pricing_step

    assert provider_router is not None
    assert "return await self._async_route_custom_tou_options(provider)" in provider_router


def test_other_custom_tou_initial_setup_routes_directly_to_custom_tariff():
    source = CONFIG_FLOW_PATH.read_text()
    provider_step = ast.get_source_segment(
        source,
        _config_flow_method("async_step_provider_selection"),
    )
    custom_step = ast.get_source_segment(
        source,
        _config_flow_method("async_step_custom_tariff"),
    )
    period_step = ast.get_source_segment(
        source,
        _config_flow_method("async_step_tariff_period"),
    )
    create_entry = ast.get_source_segment(
        source,
        _config_flow_method("_create_final_entry"),
    )

    assert provider_step is not None
    assert 'provider == "other"' in provider_step
    assert "return await self.async_step_custom_tariff()" in provider_step
    assert "return await self.async_step_aemo_config()" not in provider_step[
        provider_step.index('provider == "other"') :
    ]

    assert custom_step is not None
    assert 'step_id="custom_tariff"' in custom_step
    assert "self._custom_tariff_data = self._build_tariff_from_periods" in custom_step
    assert "return await self.async_step_battery_system()" in custom_step
    assert "skip_tariff" in custom_step

    assert period_step is not None
    assert 'step_id="tariff_period"' in period_step
    assert "self._custom_tariff_data = self._build_tariff_from_periods" in period_step

    assert create_entry is not None
    assert 'data["initial_custom_tariff"] = self._custom_tariff_data' in create_entry
    assert 'title = "PowerSync Custom TOU"' in create_entry


def test_custom_tou_tariff_periods_support_weekend_only_ranges():
    source = CONFIG_FLOW_PATH.read_text()
    initial_period_step = ast.get_source_segment(
        source,
        _config_flow_method("async_step_tariff_period"),
    )
    options_period_step = ast.get_source_segment(
        source,
        _options_flow_method("async_step_tariff_period_options"),
    )
    builder_source = ast.get_source_segment(
        source,
        _config_flow_method("_build_tariff_from_periods"),
    )

    assert initial_period_step is not None
    assert options_period_step is not None
    assert builder_source is not None
    assert '"weekends": "Weekends only (Sat-Sun)"' in initial_period_step
    assert '"weekends": "Weekends only (Sat-Sun)"' in options_period_step

    namespace = {
        "normalize_currency": lambda value, fallback: value or fallback,
        "currency_for_provider": lambda provider, hass: "AUD",
    }
    exec(textwrap.dedent(builder_source), namespace)

    ctx = type(
        "Ctx",
        (),
        {
            "_tariff_offpeak_rate": 0.15,
            "_tariff_fit_rate": 0.05,
            "_tariff_plan_name": "Red Energy TOU",
            "_selected_electricity_provider": "other",
            "_tariff_currency": None,
            "hass": None,
        },
    )()

    tariff = namespace["_build_tariff_from_periods"](
        ctx,
        [
            {
                "name": "PEAK",
                "start": 14,
                "end": 20,
                "days": "weekdays",
                "import_rate": 0.48,
                "export_rate": 0.04,
            },
            {
                "name": "SHOULDER",
                "start": 7,
                "end": 22,
                "days": "weekends",
                "import_rate": 0.28,
                "export_rate": 0.04,
            },
        ],
    )

    tou_periods = tariff["seasons"]["All Year"]["tou_periods"]

    assert {
        "fromDayOfWeek": 0,
        "toDayOfWeek": 0,
        "fromHour": 7,
        "toHour": 22,
    } in tou_periods["SHOULDER"]
    assert {
        "fromDayOfWeek": 6,
        "toDayOfWeek": 6,
        "fromHour": 7,
        "toHour": 22,
    } in tou_periods["SHOULDER"]
    assert {
        "fromDayOfWeek": 1,
        "toDayOfWeek": 5,
        "fromHour": 0,
        "toHour": 14,
    } in tou_periods["OFF_PEAK"]
    assert {
        "fromDayOfWeek": 1,
        "toDayOfWeek": 5,
        "fromHour": 20,
        "toHour": 24,
    } in tou_periods["OFF_PEAK"]
    assert {
        "fromDayOfWeek": 0,
        "toDayOfWeek": 0,
        "fromHour": 22,
        "toHour": 24,
    } in tou_periods["OFF_PEAK"]
    assert {
        "fromDayOfWeek": 6,
        "toDayOfWeek": 6,
        "fromHour": 0,
        "toHour": 7,
    } in tou_periods["OFF_PEAK"]


def test_custom_tou_tariff_builder_keeps_independent_calendar_seasons():
    source = CONFIG_FLOW_PATH.read_text()
    builder_source = ast.get_source_segment(
        source,
        _config_flow_method("_build_tariff_from_periods"),
    )
    assert builder_source is not None

    namespace = {
        "normalize_currency": lambda value, fallback: value or fallback,
        "currency_for_provider": lambda provider, hass: "AUD",
    }
    exec(textwrap.dedent(builder_source), namespace)
    ctx = type(
        "Ctx",
        (),
        {
            "_tariff_offpeak_rate": 0.21,
            "_tariff_fit_rate": 0.05,
            "_tariff_plan_name": "Seasonal TOU",
            "_selected_electricity_provider": "other",
            "_tariff_currency": "AUD",
            "_tariff_seasons": [
                {"name": "High Season", "from_month": 11, "to_month": 3},
                {"name": "Low Season", "from_month": 4, "to_month": 10},
            ],
            "hass": None,
        },
    )()

    tariff = namespace["_build_tariff_from_periods"](
        ctx,
        [
            {
                "season": "High Season",
                "name": "PEAK",
                "start": 16,
                "end": 20,
                "days": "weekdays",
                "import_rate": 0.68,
                "export_rate": 0.05,
            },
            {
                "season": "Low Season",
                "name": "PEAK",
                "start": 16,
                "end": 20,
                "days": "weekdays",
                "import_rate": 0.47,
                "export_rate": 0.05,
            },
        ],
    )

    assert tariff["seasons"]["High Season"]["fromMonth"] == 11
    assert tariff["seasons"]["High Season"]["toMonth"] == 3
    assert tariff["energy_charges"]["High Season"]["PEAK"] == 0.68
    assert tariff["energy_charges"]["Low Season"]["PEAK"] == 0.47
    assert tariff["energy_charges"]["High Season"]["OFF_PEAK"] == 0.21
    assert tariff["energy_charges"]["Low Season"]["OFF_PEAK"] == 0.21


def test_globird_plan_strings_are_available_in_setup_and_options():
    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        data = json.loads(path.read_text())
        config_step = data["config"]["step"]["globird_plan"]
        options_step = data["options"]["step"]["globird_options"]

        for step in (config_step, options_step):
            assert step["data"]["globird_plan"] == "GloBird plan"
            assert step["data"]["globird_zerohero_export_cap_kwh"] == "Super Export cap"
            assert step["data"]["globird_zerohero_import_limit_kw"] == "No-import threshold"
            assert step["data"]["globird_zerocharge_start"] == "Custom ZeroCharge start"
            assert step["data"]["globird_zerocharge_end"] == "Custom ZeroCharge end"
            assert step["data"]["globird_zerocharge_import_cap_kwh"] == "ZeroCharge daily fair-use guide (kWh)"
            assert "Jul 2026" in step["data_description"]["globird_plan"]
            assert "FOUR4FREE" in step["data_description"]["globird_plan"]
            assert "15 kWh" in step["data_description"]["globird_plan"]
            assert "12:00" in step["data_description"]["globird_zerocharge_start"]
            assert "15:00" in step["data_description"]["globird_zerocharge_end"]
            assert "fair-use guide, not a cap" in step["data_description"]["globird_zerocharge_import_cap_kwh"]
            assert "0.09 kWh total import allowance" in step["data_description"]["globird_zerohero_import_limit_kw"]


def test_globird_plan_schema_exposes_pre_and_post_jul_2026_zerocharge_fields():
    source = CONFIG_FLOW_PATH.read_text()
    helper = ast.get_source_segment(source, _top_level_function("_build_globird_plan_schema"))
    setup_step = ast.get_source_segment(
        source, _config_flow_method("async_step_globird_plan")
    )
    options_step = ast.get_source_segment(
        source, _options_flow_method("async_step_globird_options")
    )
    setup_route = ast.get_source_segment(
        source, _config_flow_method("_route_after_globird_aemo_setup")
    )
    setup_tariff = ast.get_source_segment(
        source, _config_flow_method("async_step_custom_tariff")
    )
    options_route = ast.get_source_segment(
        source, _options_flow_method("_route_after_globird_portal_options")
    )
    api_source = INIT_PATH.read_text()

    assert helper is not None
    assert setup_step is not None
    assert options_step is not None
    assert setup_route is not None
    assert setup_tariff is not None
    assert options_route is not None
    assert "GLOBIRD_PLAN_ZEROHERO_JUL_2026" in CONST_PATH.read_text()
    assert "ZeroHero Jul 2026" in CONST_PATH.read_text()
    assert "GLOBIRD_PLAN_ZEROHERO_PRE_JUL_2026" in CONST_PATH.read_text()
    assert "ZeroHero pre-Jul 2026" in CONST_PATH.read_text()
    assert "GLOBIRD_PLAN_FOUR4FREE" in CONST_PATH.read_text()
    assert "GLOBIRD_PLAN_FOUR4FREE_CUSTOM" in CONST_PATH.read_text()
    assert "FOUR4FREE — automatic from tariff source" in CONST_PATH.read_text()
    assert "FOUR4FREE — manual/custom tariff" in CONST_PATH.read_text()
    assert "CONF_GLOBIRD_ZEROCHARGE_START" in helper
    assert "CONF_GLOBIRD_ZEROCHARGE_END" in helper
    assert "CONF_GLOBIRD_ZEROCHARGE_IMPORT_CAP_KWH" in helper
    assert "CONF_GLOBIRD_ZEROCHARGE_START" in setup_step
    assert "CONF_GLOBIRD_ZEROCHARGE_END" in setup_step
    assert "CONF_GLOBIRD_ZEROCHARGE_IMPORT_CAP_KWH" in setup_step
    assert "CONF_GLOBIRD_ZEROCHARGE_START" in options_step
    assert "CONF_GLOBIRD_ZEROCHARGE_END" in options_step
    assert "CONF_GLOBIRD_ZEROCHARGE_IMPORT_CAP_KWH" in options_step
    assert "zerohero_plan_from_entry" in options_step
    assert "GLOBIRD_PLAN_FOUR4FREE_CUSTOM" in options_step
    assert "GLOBIRD_PLAN_FOUR4FREE_CUSTOM" in setup_route
    assert "async_step_custom_tariff" in setup_route
    assert 'else "FOUR4FREE"' in setup_tariff
    assert "async_step_custom_tariff_options" in options_route
    assert "GLOBIRD_PLAN_FOUR4FREE_CUSTOM" in api_source
    assert "prefer_custom_tariff" in api_source
    assert "selected FOUR4FREE manual override" in api_source
    assert "zerohero_plan_from_entry" in api_source
    assert '"globird_zerocharge_start": CONF_GLOBIRD_ZEROCHARGE_START' in api_source
    assert '"globird_zerocharge_end": CONF_GLOBIRD_ZEROCHARGE_END' in api_source
    assert (
        '"globird_zerocharge_import_cap_kwh": CONF_GLOBIRD_ZEROCHARGE_IMPORT_CAP_KWH'
        in api_source
    )


def test_provider_portal_login_is_globird_only():
    source = CONFIG_FLOW_PATH.read_text()
    init_options = ast.get_source_segment(
        source, _options_flow_method("async_step_init")
    )
    provider_portal = ast.get_source_segment(
        source, _options_flow_method("async_step_provider_portal")
    )
    flow_options = ast.get_source_segment(
        source, _options_flow_method("async_step_flow_power_options")
    )
    globird_options = ast.get_source_segment(
        source, _options_flow_method("async_step_globird_options")
    )

    assert init_options is not None
    assert provider_portal is not None
    assert flow_options is not None
    assert globird_options is not None
    assert "provider_portal" in init_options
    assert "async_step_flow_power_portal_options()" not in provider_portal
    assert "async_step_globird_portal_options()" in provider_portal
    assert "configure_flow_power_portal" not in flow_options
    assert "CONF_FLOWPOWER_EMAIL" not in flow_options
    assert "CONF_FLOWPOWER_PASSWORD" not in flow_options
    assert "configure_globird_portal" not in globird_options
    assert "CONF_GLOBIRD_EMAIL" not in globird_options
    assert "CONF_GLOBIRD_PASSWORD" not in globird_options

    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        data = json.loads(path.read_text())
        options_steps = data["options"]["step"]
        menu_options = options_steps["init"]["menu_options"]

        assert menu_options["provider_portal"] == "Provider portal login"

        flow_step = options_steps["flow_power_options"]
        assert "More > Web Data Access" in flow_step["description"]
        assert "configure_flow_power_portal" not in flow_step["data"]
        assert "flowpower_email" not in flow_step["data"]
        assert "flowpower_password" not in flow_step["data"]

        assert "flow_power_portal_options" not in options_steps

        globird_step = options_steps["globird_options"]
        assert "Provider portal login page" in globird_step["description"]
        assert "configure_globird_portal" not in globird_step["data"]
        assert "globird_email" not in globird_step["data"]
        assert "globird_password" not in globird_step["data"]

        globird_portal = options_steps["globird_portal_options"]
        assert globird_portal["title"] == "GloBird portal account"
        assert "separate from the tariff and AEMO spike settings" in globird_portal[
            "description"
        ]
        assert "connect_globird_portal" in globird_portal["data_description"]


def test_flow_power_api_key_setup_validates_and_routes_sites():
    source = CONFIG_FLOW_PATH.read_text()
    validate_source = ast.get_source_segment(
        source,
        _top_level_function("validate_flow_power_api_key"),
    )
    setup_source = ast.get_source_segment(
        source,
        _config_flow_method("async_step_flow_power_setup"),
    )
    site_source = ast.get_source_segment(
        source,
        _config_flow_method("async_step_flow_power_site"),
    )

    assert validate_source is not None
    assert setup_source is not None
    assert site_source is not None
    assert "FLOW_POWER_KWATCH_REGIONS" in validate_source
    assert "client.dispatch5mins(api_region, period=60)" in validate_source
    assert "client.predispatch30mins(api_region, period=1)" in validate_source
    assert '"site_lookup_error": site_lookup_error or "no_sites"' in validate_source
    assert "CONF_FLOWPOWER_API_KEY" in setup_source
    assert "validate_flow_power_api_key" in setup_source
    assert 'user_input.get(CONF_FLOW_POWER_STATE, "NSW1")' in setup_source
    assert 'user_input[CONF_FLOW_POWER_PRICE_SOURCE] = "kwatch" if api_key else "aemo"' in setup_source
    assert "len(self._flow_power_sites) == 1" in setup_source
    assert "async_step_flow_power_site()" in setup_source
    assert "if self._flow_power_sites" in setup_source
    assert "CONF_FLOWPOWER_NMI" in site_source
    assert "_prefill_flow_power_network_tariff" in site_source


def test_flow_power_options_collects_kwatch_key_before_network_options():
    source = CONFIG_FLOW_PATH.read_text()
    route_source = ast.get_source_segment(
        source,
        _top_level_function("_should_collect_flow_power_api_key"),
    )
    options_source = ast.get_source_segment(
        source,
        _options_flow_method("async_step_flow_power_options"),
    )
    api_source = ast.get_source_segment(
        source,
        _options_flow_method("async_step_flow_power_api_key_options"),
    )
    site_source = ast.get_source_segment(
        source,
        _options_flow_method("async_step_flow_power_site_options"),
    )
    post_key_route_source = ast.get_source_segment(
        source,
        _options_flow_method("_async_route_after_flow_power_api_key"),
    )

    assert route_source is not None
    assert options_source is not None
    assert api_source is not None
    assert site_source is not None
    assert post_key_route_source is not None
    namespace: dict[str, object] = {}
    exec(compile(route_source, "<flow-power-api-key-route>", "exec"), namespace)
    should_collect = namespace["_should_collect_flow_power_api_key"]
    assert should_collect("kwatch", False, None) is True
    assert should_collect("kwatch", False, "stored-key") is False
    assert should_collect("kwatch", True, "stored-key") is True
    assert should_collect("aemo", True, "stored-key") is True
    assert should_collect("aemo", False, None) is False

    assert 'user_input.pop("update_flow_power_api_key", False)' in options_source
    assert "_should_collect_flow_power_api_key(" in options_source
    assert "async_step_flow_power_api_key_options()" in options_source
    assert options_source.index("_should_collect_flow_power_api_key(") < (
        options_source.index('price_source == "amber"')
    )
    assert '"update_flow_power_api_key"' in options_source
    assert "validate_flow_power_api_key" in api_source
    assert "CONF_FLOWPOWER_API_KEY" in api_source
    assert "_remove_legacy_data_keys((CONF_FLOWPOWER_API_KEY,))" in api_source
    assert 'self._get_option(CONF_FLOW_POWER_STATE, "NSW1")' in api_source
    assert "async_step_flow_power_site_options()" in api_source
    assert "_async_route_after_flow_power_api_key()" in api_source
    assert "CONF_FLOWPOWER_NMI" in site_source
    assert "_async_route_after_flow_power_api_key()" in site_source
    assert 'price_source == "amber"' in post_key_route_source
    assert "async_step_flow_power_amber_token()" in post_key_route_source
    assert "async_step_flow_power_network_options()" in post_key_route_source

    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        flow_step = json.loads(path.read_text())["options"]["step"][
            "flow_power_options"
        ]
        assert flow_step["data"]["update_flow_power_api_key"] == (
            "Enter or replace Flow Power API key"
        )
        assert "keep the currently stored key unchanged" in flow_step[
            "data_description"
        ]["update_flow_power_api_key"]


def test_amber_site_selection_prefers_valid_then_active_sites():
    helper = _top_level_function("_preferred_amber_site_id")
    validator = _top_level_function("_validated_amber_site_id")
    pending_guard = _top_level_function("_pending_amber_site_required")
    module = ast.Module(
        body=[helper, validator, pending_guard],
        type_ignores=[],
    )
    ast.fix_missing_locations(module)
    namespace = {"Any": object}
    exec(compile(module, str(CONFIG_FLOW_PATH), "exec"), namespace)
    preferred_site = namespace["_preferred_amber_site_id"]
    validated_site = namespace["_validated_amber_site_id"]
    site_required = namespace["_pending_amber_site_required"]

    sites = [
        {"id": "closed-site", "status": "closed"},
        {"id": "active-site", "status": "active"},
    ]
    assert preferred_site(sites, "closed-site") == "closed-site"
    assert preferred_site(sites, "active-site") == "active-site"
    assert preferred_site(sites, "missing-site") == "active-site"
    assert preferred_site(sites) == "active-site"
    assert preferred_site([]) is None
    assert validated_site(sites, "active-site") == "active-site"
    assert validated_site(sites, "attacker-site") is None
    assert validated_site(sites, None) is None
    assert site_required(sites, "replacement-token", None) is True
    assert site_required(sites, "replacement-token", "attacker-site") is True
    assert site_required(sites, "replacement-token", "active-site") is False
    assert site_required([], "replacement-token", None) is False
    assert site_required(sites, None, None) is False


def test_amber_provider_switch_is_atomic_and_preserves_valid_site_selection():
    source = CONFIG_FLOW_PATH.read_text()
    pricing_source = ast.get_source_segment(
        source,
        _options_flow_method("async_step_pricing"),
    )
    provider_helper = ast.get_source_segment(
        source,
        _options_flow_method("_electricity_provider"),
    )
    amber_source = ast.get_source_segment(
        source,
        _options_flow_method("async_step_amber_options"),
    )
    save_source = ast.get_source_segment(
        source,
        _options_flow_method("_save_and_finish"),
    )

    assert pricing_source is not None
    assert provider_helper is not None
    assert amber_source is not None
    assert save_source is not None
    assert "async_update_entry" not in pricing_source
    assert 'getattr(self, "_provider", None)' in provider_helper
    assert '(user_input.get("update_amber_token") or "").strip()' in amber_source
    assert 'errors["base"] = "no_token_provided"' in amber_source
    assert "_validated_amber_site_id(" in amber_source
    assert "_pending_amber_site_required(" in amber_source
    assert 'errors[CONF_AMBER_SITE_ID] = "invalid_site"' in amber_source
    assert "async_update_entry" not in amber_source
    assert 'user_input["update_amber_token"] = ""' in amber_source
    assert "default=default_site_id" in amber_source
    assert 'getattr(self, "_pending_amber_token", None)' in save_source
    assert 'getattr(self, "_pending_amber_site_id", None)' in save_source
    assert "new_data[CONF_AMBER_API_TOKEN]" in save_source
    assert "new_data[CONF_AMBER_SITE_ID]" in save_source


def test_amber_token_rotation_persists_selected_site_in_same_submission():
    helper = _top_level_function("_preferred_amber_site_id")
    validator = _top_level_function("_validated_amber_site_id")
    flatten = _top_level_function("_flatten_form_sections")
    save_method = _options_flow_method("_save_and_finish")
    method = _options_flow_method("async_step_amber_options")
    module = ast.Module(
        body=[helper, validator, flatten, save_method, method],
        type_ignores=[],
    )
    ast.fix_missing_locations(module)

    async def validate_amber_token(_hass, token):
        assert token == "replacement-token"
        return {
            "success": True,
            "sites": [
                {"id": "closed-site", "status": "closed"},
                {"id": "active-site", "status": "active"},
            ],
        }

    namespace = {
        "Any": object,
        "FlowResult": object,
        "BATTERY_SYSTEM_TESLA": "tesla",
        "CONF_BATTERY_SYSTEM": "battery_system",
        "CONF_AMBER_API_TOKEN": "amber_api_token",
        "CONF_AMBER_SITE_ID": "amber_site_id",
        "CONF_ELECTRICITY_PROVIDER": "electricity_provider",
        "validate_amber_token": validate_amber_token,
        "AMBER_OPTIONS_SECTIONS": {},
        "_LOGGER": SimpleNamespace(info=lambda *args: None),
    }
    exec(compile(module, str(CONFIG_FLOW_PATH), "exec"), namespace)

    entry = SimpleNamespace(
        data={"battery_system": "tesla"},
        options={"electricity_provider": "flow_power", "unchanged": True},
    )

    class ConfigEntries:
        def async_update_entry(self, target, **changes):
            if "data" in changes:
                target.data = dict(changes["data"])
            if "options" in changes:
                target.options = dict(changes["options"])

    class Flow:
        _from_menu = True
        _save_and_finish = namespace["_save_and_finish"]

        def __init__(self):
            self.config_entry = entry
            self.hass = SimpleNamespace(config_entries=ConfigEntries())

        def _apply_legacy_data_key_removals(self):
            return None

        def async_create_entry(self, *, title, data):
            return {"type": "create_entry", "title": title, "data": data}

    flow = Flow()
    result = asyncio.run(
        namespace["async_step_amber_options"](
            flow,
            {
                "update_amber_token": " replacement-token ",
                "amber_site_id": "active-site",
                "auto_sync_enabled": True,
            },
        )
    )

    assert entry.data["amber_api_token"] == "replacement-token"
    assert entry.data["amber_site_id"] == "active-site"
    assert result["data"]["electricity_provider"] == "amber"
    assert result["data"]["auto_sync_enabled"] is True
    assert result["data"]["unchanged"] is True
    assert "update_amber_token" not in result["data"]


def test_flow_power_network_tariff_prefill_preserves_manual_selection():
    helper = ast.get_source_segment(
        CONFIG_FLOW_PATH.read_text(),
        _top_level_function("_prefill_flow_power_network_tariff"),
    )

    assert helper is not None
    assert "CONF_FLOWPOWER_NETWORK_TARIFF" in helper
    assert "flow_data.get(CONF_FP_NETWORK) or flow_data.get(CONF_FP_TARIFF_CODE)" in helper
    assert "get_tariff_codes_for_network" in helper


def test_globird_portal_login_errors_are_translated_for_setup_and_options():
    provider_error_keys = {
        "cannot_connect",
        "invalid_globird_auth",
        "captcha_required",
        "unknown",
    }

    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        data = json.loads(path.read_text())
        config_errors = data["config"]["error"]
        options_errors = data["options"]["error"]

        for key in provider_error_keys:
            assert config_errors.get(key), f"{path.name} missing config error {key}"
            assert options_errors.get(key), f"{path.name} missing options error {key}"


def test_globird_options_login_uses_shared_credential_validator():
    source = CONFIG_FLOW_PATH.read_text()
    helper = next(
        node
        for node in _module_tree().body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "_validate_globird_credentials"
    )
    method = _options_flow_method("async_step_globird_portal_login_options")
    helper_source = ast.get_source_segment(source, helper)
    method_source = ast.get_source_segment(source, method)

    assert helper_source is not None
    assert "GloBirdClient" in helper_source
    assert method_source is not None
    assert "await _validate_globird_credentials(" in method_source
    assert "self._validate_globird_credentials" not in method_source


def test_optimization_options_exposes_enabled_toggle():
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_optimization")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "CONF_OPTIMIZATION_ENABLED" in method_source
    assert "new_options[CONF_OPTIMIZATION_ENABLED] = optimization_enabled" in method_source
    assert "CONF_OPTIMIZATION_AUTO_APPLY_RESERVE" in method_source
    assert (
        "new_options[CONF_OPTIMIZATION_AUTO_APPLY_RESERVE] = auto_apply_reserve_enabled"
        in method_source
    )
    assert "CONF_OPTIMIZATION_MANUAL_RESERVE" in method_source
    assert "CONF_OPTIMIZATION_EV_INTEGRATION" in method_source
    assert "new_options[CONF_OPTIMIZATION_EV_INTEGRATION] = ev_integration_enabled" in method_source
    assert "CONF_OPTIMIZATION_PLANNED_EV_LOAD_ENTITY" in method_source
    assert "planned_ev_load_entity = _normalize_optional_entity(" in method_source
    assert (
        "new_options[CONF_OPTIMIZATION_PLANNED_EV_LOAD_ENTITY] = planned_ev_load_entity"
        in method_source
    )
    assert "planned_ev_load_entity" in method_source
    assert "CONF_MONITORING_MODE" in method_source
    assert "new_options[CONF_MONITORING_MODE] = monitoring_mode" in method_source
    assert "monitoring_handoff = monitoring_mode and not previous_monitoring_mode" in method_source
    assert "await async_prepare_monitoring_handoff(" in method_source
    assert '"_monitoring_enable_restore_pending"' not in method_source
    assert "battery_system == BATTERY_SYSTEM_SIGENERGY and monitoring_mode" not in method_source
    assert "SERVICE_RESTORE_NORMAL" not in method_source
    assert "CONF_HARDWARE_BACKUP_RESERVE" in method_source
    assert "new_options[CONF_HARDWARE_BACKUP_RESERVE] = hardware_backup_reserve" in method_source
    assert 'new_options.pop("_user_backup_reserve", None)' in method_source
    schema_source = method_source[method_source.index("schema_fields") :]
    assert (
        schema_source.index("CONF_OPTIMIZATION_ENABLED")
        < schema_source.index("CONF_OPTIMIZATION_AUTO_APPLY_RESERVE")
        < schema_source.index("CONF_OPTIMIZATION_EV_INTEGRATION")
        < schema_source.index("CONF_OPTIMIZATION_PLANNED_EV_LOAD_ENTITY")
        < schema_source.index("CONF_MONITORING_MODE")
    )
    assert (
        method_source.index("CONF_OPTIMIZATION_BACKUP_RESERVE")
        < method_source.index("CONF_HARDWARE_BACKUP_RESERVE")
        < method_source.index("CONF_OPTIMIZATION_BATTERY_CAPACITY_WH")
    )
    assert "CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED" in method_source
    assert "new_options[CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED] = spread_export_enabled" in method_source
    assert "CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED" in method_source
    assert "new_options[CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED] = spread_import_enabled" in method_source
    assert "CONF_OPTIMIZATION_DISABLE_IDLE" in method_source
    assert "new_options[CONF_OPTIMIZATION_DISABLE_IDLE] = disable_idle" in method_source
    assert "supports_no_idle_mode_provider" not in method_source
    assert "CONF_PROFIT_MAX_ENABLED" in method_source
    assert "new_options[CONF_PROFIT_MAX_ENABLED] = profit_max_enabled" in method_source
    assert "new_options[CONF_CHARGE_BY_TIME_ENABLED] = charge_by_time_enabled" in method_source
    assert (
        method_source.index("CONF_PROFIT_MAX_ENABLED")
        < method_source.index("CONF_CHARGE_BY_TIME_ENABLED")
        < method_source.index("CONF_CHARGE_BY_TIME_TARGET_TIME")
    )
    assert "optimization_provider != OPT_PROVIDER_POWERSYNC" in method_source

    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        step = json.loads(path.read_text())["options"]["step"]["optimization"]
        assert (
            step["data"]["optimization_auto_apply_reserve"]
            == "Auto-apply optimizer reserve"
        )
        assert "Natural self-consumption may continue" in step[
            "data_description"
        ]["optimization_auto_apply_reserve"]
        assert step["data"]["optimization_disable_idle"] == "Disable idle mode"
        assert "any electricity provider" in step["data_description"][
            "optimization_disable_idle"
        ]


def test_battery_init_options_do_not_mix_optimization_settings():
    source = CONFIG_FLOW_PATH.read_text()

    for method_name in (
        "async_step_init_tesla",
        "async_step_init_sigenergy",
        "async_step_init_sungrow",
        "async_step_init_foxess",
        "async_step_init_goodwe",
    ):
        method = _options_flow_method(method_name)
        method_source = ast.get_source_segment(source, method)

        assert method_source is not None
        assert "CONF_OPTIMIZATION_PROVIDER" not in method_source
        assert "CONF_OPTIMIZATION_BACKUP_RESERVE" not in method_source
        assert "CONF_OPTIMIZATION_MAX_GRID_IMPORT_W" not in method_source
        assert "CONF_OPTIMIZATION_MAX_GRID_EXPORT_W" not in method_source

    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        options_steps = json.loads(path.read_text())["options"]["step"]
        for step_name in (
            "init_tesla",
            "init_sigenergy",
            "init_sungrow",
            "init_foxess",
            "init_goodwe",
        ):
            step = options_steps[step_name]

            assert "optimization_provider" not in step.get("data", {})
            assert "optimization_backup_reserve" not in step.get("data", {})
            assert "optimization_max_grid_import_w" not in step.get("data", {})
            assert "optimization_max_grid_export_w" not in step.get("data", {})
            assert "optimization_provider" not in step.get("data_description", {})
            assert "optimization_backup_reserve" not in step.get("data_description", {})
            assert "optimization_max_grid_import_w" not in step.get("data_description", {})
            assert "optimization_max_grid_export_w" not in step.get("data_description", {})
            assert "optimization" not in step["description"].lower()


def test_optimization_options_schedules_reload_after_flow_response():
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_optimization")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    skip_reload_index = method_source.index('entry_data["_skip_reload"] = True')
    update_entry_index = method_source.index(
        "self.hass.config_entries.async_update_entry"
    )
    schedule_reload_index = method_source.index("self.hass.async_create_task")
    create_entry_index = method_source.index("return self.async_create_entry")

    assert skip_reload_index < update_entry_index
    assert update_entry_index < schedule_reload_index < create_entry_index
    assert (
        "self.hass.config_entries.async_reload(self.config_entry.entry_id)"
        in method_source
    )


def test_optimization_options_skip_reload_flag_is_gated_on_persisted_change():
    """OB-21: resubmitting the options flow with unchanged data/options must
    not set _skip_reload, or a later genuine structural change's update
    listener pops the stale flag and its reload is silently swallowed."""
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_optimization")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    persisted_changed_index = method_source.index("persisted_changed = (")
    skip_reload_index = method_source.index('entry_data["_skip_reload"] = True')
    update_entry_index = method_source.index(
        "self.hass.config_entries.async_update_entry"
    )

    assert persisted_changed_index < skip_reload_index < update_entry_index
    guard_source = method_source[persisted_changed_index:skip_reload_index]
    assert "new_data != dict(self.config_entry.data)" in guard_source
    assert "new_options != dict(self.config_entry.options)" in guard_source
    assert "and persisted_changed" in guard_source


def test_optimization_options_apply_tunables_in_place_without_reload():
    """Pure optimiser tunables apply live (no reload); structural keys reload."""
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_optimization")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    # Optimiser tunables are pushed into the running coordinator via the same
    # in-place path the mobile app uses, instead of a full reload.
    assert "await coordinator.set_settings(" in method_source
    assert "structural_change" in method_source
    # Structural keys still force a full reload. The auto-apply toggle is one of
    # them (it drives the reserve-transition logic), so it reloads rather than
    # applying live.
    assert "CONF_OPTIMIZATION_AUTO_APPLY_RESERVE" in method_source
    # EV integration toggle must reload — set_settings only flips the overlay
    # flag and never starts/stops the EV coordinator that schedules charging.
    assert "_opt_changed(CONF_OPTIMIZATION_EV_INTEGRATION" in method_source
    assert (
        "self.hass.config_entries.async_reload(self.config_entry.entry_id)"
        in method_source
    )
    update_entry_index = method_source.index(
        "self.hass.config_entries.async_update_entry"
    )
    set_settings_index = method_source.index("await coordinator.set_settings(")
    assert update_entry_index < set_settings_index
    assert "await coordinator._run_optimization()" not in method_source


def test_optimization_options_reconciles_unchanged_no_idle_runtime_state():
    """An unchanged saved No Idle value must still reach the coordinator.

    This repairs runtime/config divergence after an update without requiring
    the user to save off and then on merely to force a structural reload.
    """
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_optimization")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    live_settings_start = method_source.index("live_settings = {")
    live_settings_end = method_source.index(
        "await coordinator.set_settings(live_settings)"
    )
    live_settings_source = method_source[live_settings_start:live_settings_end]

    assert '"disable_idle_enabled": disable_idle' in live_settings_source


def test_optimization_settings_api_exposes_planned_ev_load_entity():
    source = INIT_PATH.read_text()
    get_method = _init_class_method("OptimizationSettingsView", "get")
    post_method = _init_class_method("OptimizationSettingsView", "post")
    get_source = ast.get_source_segment(source, get_method)
    post_source = ast.get_source_segment(source, post_method)

    assert get_source is not None
    assert post_source is not None
    assert '"planned_ev_load_entity"' in get_source
    assert "CONF_OPTIMIZATION_PLANNED_EV_LOAD_ENTITY" in get_source
    assert "opt_coordinator._planned_ev_load_entity_id" in get_source
    assert '"planned_ev_load_entity"' in post_source
    assert "raw_entity.strip() if isinstance(raw_entity, str) else None" in post_source
    assert "new_data[CONF_OPTIMIZATION_PLANNED_EV_LOAD_ENTITY] = entity_id" in post_source
    assert "new_options[CONF_OPTIMIZATION_PLANNED_EV_LOAD_ENTITY] = entity_id" in post_source
    assert "entity_id or 'cleared'" in post_source
    assert '"max_grid_export_w"' in get_source
    assert "CONF_OPTIMIZATION_MAX_GRID_EXPORT_W" in get_source
    assert '"max_grid_export_w"' in post_source
    assert "Cleared max_grid_export_w" in post_source


def test_max_grid_charge_price_form_is_always_cents_ticket_215():
    """Ticket 215: entering 1 c/kWh was saved as $1/kWh and shown as 100 c/kWh."""
    cents_to_price = _run_top_level_function("_form_optional_cents_to_price")
    price_to_cents = _run_top_level_function("_stored_optional_price_to_cents")

    assert cents_to_price(1) == 0.01
    assert price_to_cents(cents_to_price(1)) == 1
    assert cents_to_price(0.5) == 0.005
    assert price_to_cents(cents_to_price(0.5)) == 0.5
    assert cents_to_price(30) == 0.3
    assert price_to_cents(cents_to_price(30)) == 30
    # A cap above $1/kWh survives a reopen/resubmit unchanged.
    assert cents_to_price(150) == 1.5
    assert price_to_cents(1.5) == 150
    assert cents_to_price(price_to_cents(1.5)) == 1.5
    # Exactly $1/kWh is 100 c/kWh both ways.
    assert price_to_cents(1.0) == 100
    for cleared in (None, "", 0, -5, "abc", float("nan"), float("inf")):
        assert cents_to_price(cleared) is None
    assert price_to_cents(None) == 0.0


def test_max_grid_charge_price_settings_paths_have_no_dollar_guess_ticket_215():
    """Every cents->dollars write and dollars->cents read is unconditional."""
    init_source = INIT_PATH.read_text()
    config_source = CONFIG_FLOW_PATH.read_text()
    coordinator_source = (
        CONFIG_FLOW_PATH.parent / "optimization" / "coordinator.py"
    ).read_text()

    assert "price_cap / 100.0 if price_cap > 1 else price_cap" not in init_source
    assert "price_cap = round(price_cap / 100.0, 8)" in init_source
    assert "if parsed <= 1 else round(parsed, 3)" not in init_source
    assert "if parsed > 1:\n            parsed = parsed / 100.0" not in coordinator_source
    # The options flow hands the coordinator cents, like min_export_price.
    assert "round(max_grid_charge_price * 100.0, 6)" in config_source
    assert '"max_grid_charge_price": max_grid_charge_price,' not in config_source
    # Caps set from the mobile app above 200 c/kWh must still resubmit.
    assert (
        "default=current_max_grid_charge_price,\n"
        "                ): NumberSelector(NumberSelectorConfig(\n"
        '                    min=0, max=5000, step=0.1, unit_of_measurement="c/kWh",'
    ) in config_source


def test_optimization_settings_api_splits_manual_and_auto_applied_reserve():
    source = INIT_PATH.read_text()
    get_method = _init_class_method("OptimizationSettingsView", "get")
    get_source = ast.get_source_segment(source, get_method)

    assert get_source is not None
    assert "split_optimizer_reserve_values(" in get_source
    assert "manual_reserve=manual_backup_reserve" in get_source
    assert '"backup_reserve": round(displayed_backup_reserve * 100)' in get_source
    # The read-only applied reserve follows a Controlled Calibration drain.
    assert "round(opt_coordinator.active_optimizer_reserve * 100)" in get_source
    assert "if applied_backup_reserve is not None" in get_source
    assert '"auto_applied_optimizer_reserve": None' in get_source


def test_optimization_settings_api_treats_omitted_fields_as_unchanged():
    source = INIT_PATH.read_text()
    post_method = _init_class_method("OptimizationSettingsView", "post")
    post_source = ast.get_source_segment(source, post_method)

    assert post_source is not None
    for key in (
        "allow_grid_charge",
        "max_grid_charge_price",
        "grid_charge_soc_cap",
        "max_grid_export_w",
        "spread_export_enabled",
        "spread_import_enabled",
        "disable_idle_enabled",
    ):
        assert f'if "{key}" in settings:' in post_source

    assert "new_options.update(settings)" not in post_source


def test_optimization_settings_api_backgrounds_slow_enabled_transitions():
    """Mobile settings writes must return before inverter restore completes."""
    source = INIT_PATH.read_text()
    post_method = _init_class_method("OptimizationSettingsView", "post")
    post_source = ast.get_source_segment(source, post_method)

    assert post_source is not None
    coordinator_branch = post_source.split(
        "# If coordinator exists, use it",
        1,
    )[1].split(
        "# Otherwise, update config entry directly",
        1,
    )[0]
    assert '"enabled" in settings' in coordinator_branch
    assert "async def _apply_optimizer_settings_transition" in coordinator_branch
    assert "async_create_task(" in coordinator_branch
    assert "_optimization_settings_transition_task" in coordinator_branch
    assert "_optimization_settings_target_enabled" in coordinator_branch
    assert "Optimizer transition continuing in background" in coordinator_branch


def test_optimization_settings_api_returns_before_slow_disable_completes():
    """Behavioral: the HTTP response is not coupled to hardware cleanup."""
    post_source = textwrap.dedent(
        ast.get_source_segment(
            INIT_PATH.read_text(),
            _init_class_method("OptimizationSettingsView", "post"),
        )
    )

    class _FakeEntry:
        entry_id = "entry-1"
        data = {}
        options = {"optimization_enabled": True}

    entry = _FakeEntry()

    class _FakeConfigEntries:
        def async_entries(self, _domain):
            return [entry]

        def async_update_entry(self, target, *, options=None, data=None):
            if options is not None:
                target.options = dict(options)
            if data is not None:
                target.data = dict(data)

    class _FakeCoordinator:
        enabled = True

        def __init__(self):
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def set_settings(self, settings):
            self.started.set()
            await self.release.wait()
            self.enabled = bool(settings["enabled"])
            return {"success": True, "changes": ["disabled"]}

    coordinator = _FakeCoordinator()
    entry_data = {"optimization_coordinator": coordinator}
    hass = SimpleNamespace(
        config_entries=_FakeConfigEntries(),
        data={"power_sync": {"entry-1": entry_data}},
        async_create_task=asyncio.create_task,
    )
    namespace = {
        "asyncio": asyncio,
        "CONF_OPTIMIZATION_ENABLED": "optimization_enabled",
        "DOMAIN": "power_sync",
        "_LOGGER": SimpleNamespace(
            warning=lambda *args, **kwargs: None,
            error=lambda *args, **kwargs: None,
        ),
        "web": SimpleNamespace(
            Request=object,
            Response=object,
            json_response=lambda payload, status=200: {
                **payload,
                "_status": status,
            },
        ),
    }
    exec(post_source, namespace)

    async def scenario():
        request = SimpleNamespace(
            json=lambda: _async_value({"enabled": False})
        )
        response = await asyncio.wait_for(
            namespace["post"](SimpleNamespace(_hass=hass), request),
            timeout=0.1,
        )
        assert response["success"] is True
        assert response["message"] == (
            "Optimizer transition continuing in background"
        )

        await asyncio.wait_for(coordinator.started.wait(), timeout=0.1)
        assert entry.options["optimization_enabled"] is False
        transition = entry_data["_optimization_settings_transition_task"]
        assert not transition.done()

        coordinator.release.set()
        await asyncio.wait_for(transition, timeout=0.1)
        await asyncio.sleep(0)
        assert coordinator.enabled is False
        assert "_optimization_settings_transition_task" not in entry_data

    async def _async_value(value):
        return value

    asyncio.run(scenario())


def test_neovolt_surplus_balancer_selector_is_in_optimization_options():
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_optimization")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "if battery_system == BATTERY_SYSTEM_NEOVOLT:" in method_source
    assert "CONF_NEOVOLT_SURPLUS_BALANCER_MODE" in method_source
    assert "NEOVOLT_SURPLUS_BALANCER_MODES" in method_source
    assert (
        method_source.index("CONF_OPTIMIZATION_ENABLED")
        < method_source.index("CONF_NEOVOLT_SURPLUS_BALANCER_MODE")
        < method_source.index("CONF_OPTIMIZATION_BACKUP_RESERVE")
    )


def test_initial_smart_optimization_configuration_exposes_enabled_toggle():
    source = CONFIG_FLOW_PATH.read_text()
    method = _config_flow_method("async_step_ml_options")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "CONF_OPTIMIZATION_PROVIDER" in method_source
    assert "self._optimization_provider = optimization_provider" in method_source
    assert "CONF_OPTIMIZATION_ENABLED" in method_source
    assert "user_input.get(CONF_OPTIMIZATION_ENABLED, True)" in method_source
    assert "CONF_OPTIMIZATION_AUTO_APPLY_RESERVE" in method_source
    assert "CONF_OPTIMIZATION_MANUAL_RESERVE" in method_source
    assert "CONF_OPTIMIZATION_EV_INTEGRATION" in method_source
    assert "user_input.get(CONF_OPTIMIZATION_EV_INTEGRATION, False)" in method_source
    assert "CONF_OPTIMIZATION_PLANNED_EV_LOAD_ENTITY" in method_source
    assert "_normalize_optional_entity(" in method_source
    assert "user_input.get(CONF_OPTIMIZATION_PLANNED_EV_LOAD_ENTITY)" in method_source
    assert "CONF_MONITORING_MODE" in method_source
    assert "user_input.get(CONF_MONITORING_MODE, False)" in method_source
    assert "CONF_HARDWARE_BACKUP_RESERVE" in method_source
    schema_source = method_source[method_source.index("schema_fields") :]
    assert (
        schema_source.index("CONF_OPTIMIZATION_ENABLED")
        < schema_source.index("CONF_OPTIMIZATION_AUTO_APPLY_RESERVE")
        < schema_source.index("CONF_OPTIMIZATION_EV_INTEGRATION")
        < schema_source.index("CONF_OPTIMIZATION_PLANNED_EV_LOAD_ENTITY")
        < schema_source.index("CONF_MONITORING_MODE")
    )
    assert (
        method_source.index("CONF_OPTIMIZATION_BACKUP_RESERVE")
        < method_source.index("CONF_HARDWARE_BACKUP_RESERVE")
        < method_source.index("CONF_OPTIMIZATION_BATTERY_CAPACITY_WH")
    )
    assert "CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED" in method_source
    assert "user_input.get(CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED" in method_source
    assert "CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED" in method_source
    assert "user_input.get(CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED" in method_source
    assert "CONF_OPTIMIZATION_DISABLE_IDLE" in method_source
    assert "user_input.get(CONF_OPTIMIZATION_DISABLE_IDLE, False)" in method_source
    assert "supports_no_idle_mode_provider" not in method_source
    assert "CONF_PROFIT_MAX_ENABLED" in method_source
    assert "battery_goal_flags(user_input)" in method_source
    assert "CONF_BATTERY_GOAL" in method_source
    assert "CONF_CHARGE_BY_TIME_ENABLED" in method_source
    assert "user_input.get(CONF_CHARGE_BY_TIME_ENABLED, False)" in method_source
    assert (
        method_source.index("CONF_PROFIT_MAX_ENABLED")
        < method_source.index("CONF_CHARGE_BY_TIME_ENABLED")
        < method_source.index("CONF_CHARGE_BY_TIME_TARGET_TIME")
    )

    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        step = json.loads(path.read_text())["config"]["step"]["ml_options"]
        assert (
            step["data"]["optimization_auto_apply_reserve"]
            == "Auto-apply optimizer reserve"
        )
        assert "Natural self-consumption may continue" in step[
            "data_description"
        ]["optimization_auto_apply_reserve"]
        assert step["data"]["optimization_disable_idle"] == "Disable idle mode"
        assert "any electricity provider" in step["data_description"][
            "optimization_disable_idle"
        ]


def test_initial_smart_optimization_saves_charge_by_time_aliases_to_ml_options():
    source = CONFIG_FLOW_PATH.read_text()
    method = _config_flow_method("async_step_ml_options")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "data[CONF_PROFIT_MAX_TARGET_TIME]" not in method_source
    assert "data[CONF_PROFIT_MAX_TARGET_SOC]" not in method_source
    assert (
        "self._ml_options[CONF_PROFIT_MAX_TARGET_TIME] = self._ml_options[\n"
        "                    CONF_CHARGE_BY_TIME_TARGET_TIME"
    ) in method_source
    assert (
        "self._ml_options[CONF_PROFIT_MAX_TARGET_SOC] = self._ml_options[\n"
        "                    CONF_CHARGE_BY_TIME_TARGET_SOC"
    ) in method_source


def test_no_idle_option_is_available_for_every_provider():
    source = CONFIG_FLOW_PATH.read_text()
    initial_method = _config_flow_method("async_step_ml_options")
    initial_source = ast.get_source_segment(source, initial_method)
    options_method = _options_flow_method("async_step_optimization")
    options_source = ast.get_source_segment(source, options_method)

    assert initial_source is not None
    assert options_source is not None
    for method_source in (initial_source, options_source):
        assert "CONF_OPTIMIZATION_DISABLE_IDLE" in method_source
        assert "supports_no_idle_mode_provider" not in method_source
        assert "if supports_no_idle_mode:" not in method_source
        assert "BooleanSelector()" in method_source


def test_powerwall_smart_optimization_hides_spread_options():
    source = CONFIG_FLOW_PATH.read_text()

    initial_method = _config_flow_method("async_step_ml_options")
    initial_source = ast.get_source_segment(source, initial_method)
    options_method = _options_flow_method("async_step_optimization")
    options_source = ast.get_source_segment(source, options_method)

    assert initial_source is not None
    assert options_source is not None
    assert "is_tesla = battery_system == BATTERY_SYSTEM_TESLA" in initial_source
    assert "is_tesla = battery_system == BATTERY_SYSTEM_TESLA" in options_source

    # Options expose spread to Tesla only once local battery dispatch is
    # paired (781bfbc3); initial setup has no paired gateway yet.
    assert "False\n                    if is_tesla" in initial_source
    assert (
        "supports_spread = not is_tesla or local_battery_dispatch_configured("
        in options_source
    )
    assert "False\n                    if not supports_spread" in options_source
    for method_source, gate in (
        (initial_source, "if not is_tesla:"),
        (options_source, "if supports_spread:"),
    ):
        spread_block_start = method_source.index(gate)
        profit_block_start = method_source.index(
            "CONF_BATTERY_GOAL",
            spread_block_start,
        )
        spread_schema_block = method_source[spread_block_start:profit_block_start]

        assert "CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED" in spread_schema_block
        assert "CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED" in spread_schema_block


def test_initial_setup_routes_to_combined_optimization_options_page():
    source = CONFIG_FLOW_PATH.read_text()
    method = _config_flow_method("async_step_battery_system")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "return await self.async_step_ml_options()" in method_source
    assert "return await self.async_step_optimization_provider()" not in method_source


def test_options_menu_exposes_editable_battery_system_section():
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_init")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert '"battery_system",' in method_source
    assert '"battery_connection_profile",' in method_source
    assert "battery_system = self._effective_battery_system()" in method_source
    assert 'menu_options.append("alphaess_connection")' in method_source
    assert 'menu_options.append("anker_solix")' in method_source
    assert 'menu_options.append("custom_battery")' in method_source


def test_options_menu_keeps_optimizer_grouped_and_specialists_under_advanced():
    source = CONFIG_FLOW_PATH.read_text()
    init_source = ast.get_source_segment(
        source, _options_flow_method("async_step_init")
    )
    advanced_source = ast.get_source_segment(
        source, _options_flow_method("async_step_advanced")
    )
    back_source = ast.get_source_segment(
        source, _options_flow_method("async_step_back")
    )

    assert init_source is not None
    assert advanced_source is not None
    assert back_source is not None
    for owner_section in (
        '"optimization"',
        '"ev_charging"',
        '"advanced"',
    ):
        assert owner_section in init_source
    for specialist_section in (
        '"network_export"',
        '"inverter"',
        '"curtailment"',
        '"demand_charges"',
        '"weather"',
        '"auto_update"',
        '"cloud_flow"',
    ):
        assert specialist_section not in init_source
        assert specialist_section in advanced_source
    for split_optimizer_section in (
        '"battery_control"',
        '"battery_specs"',
        '"site_limits"',
    ):
        assert split_optimizer_section not in init_source

    assert "BATTERY_SYSTEM_SUNGROW" in advanced_source
    assert 'menu_options.append("history_relink")' in advanced_source
    assert '"back"' in advanced_source
    assert "return await self.async_step_init()" in back_source

    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        steps = json.loads(path.read_text())["options"]["step"]
        assert steps["init"]["menu_options"]["advanced"] == "Advanced settings"
        assert (
            steps["advanced"]["menu_options"]["back"]
            == "Back to PowerSync settings"
        )
        assert "network_export" not in steps["init"]["menu_options"]
        assert "network_export" in steps["advanced"]["menu_options"]
        assert "safely leave these alone" in steps["advanced"]["description"]


@pytest.mark.parametrize(("previous", "new_charge"), [(0.0, 1.42), (1.42, 0.0)])
def test_native_optimizer_saves_daily_supply_charge_for_custom_tou(
    previous, new_charge,
):
    constants = load_real_power_sync_const()
    settings = load_power_sync_submodule("settings_metadata")
    daily_cost = load_power_sync_submodule("daily_cost")
    namespace = {
        **{name: value for name, value in vars(constants).items() if name.isupper()},
        "__package__": settings.__package__,
        "tesla_electric": load_power_sync_submodule("tesla_electric"),
        "_default_optimizer_specs_for": lambda system: (10000, 5000, 5000),
        "merge_optimization_section_input": settings.merge_optimization_section_input,
        "parse_cost_neutral_daily_target": load_power_sync_submodule(
            "optimization.cost_neutral"
        ).parse_cost_neutral_daily_target,
        "apply_ai_summary_settings": lambda options, changes: (options, {}),
        "configured_local_timeout": lambda entry: 30,
        "configured_openai_model": lambda entry: "",
        "configured_auto_refresh_interval": lambda entry: 60,
    }
    methods = [
        _options_flow_method(name, implementation=False)
        for name in ("async_step_optimization", "_async_optimization_section", "_async_step_optimization")
    ]
    module = ast.Module(
        body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), *methods],
        type_ignores=[],
    )
    exec(compile(ast.fix_missing_locations(module), str(CONFIG_FLOW_PATH), "exec"), namespace)

    class Flow:
        async_step_optimization = namespace["async_step_optimization"]
        _async_optimization_section = namespace["_async_optimization_section"]

        def __init__(self):
            self.config_entry = SimpleNamespace(
                entry_id="test",
                data={"electricity_provider": "tou_only", "optimization_provider": "native"},
                options={"daily_supply_charge": previous},
            )
            self.hass = SimpleNamespace(
                data={},
                config_entries=SimpleNamespace(
                    async_update_entry=lambda entry, **kwargs: vars(entry).update(kwargs),
                    async_reload=lambda entry_id: None,
                ),
                async_create_task=lambda task: None,
            )

        async def _async_step_optimization(self, user_input, **kwargs):
            if user_input is None:
                self._optimization_visible_fields = {"daily_supply_charge", "optimization_provider"}
                self._optimization_form_values = {}
                return
            return await namespace["_async_step_optimization"](self, user_input, **kwargs)

        def _get_option(self, key, default=None):
            return self.config_entry.options.get(key, self.config_entry.data.get(key, default))

        def _effective_battery_system(self):
            return constants.BATTERY_SYSTEM_GOODWE

        def async_create_entry(self, **kwargs):
            return kwargs

    flow = Flow()
    result = asyncio.run(flow.async_step_optimization(
        {"core_goals": {"optimization_provider": "native", "daily_supply_charge": new_charge}}
    ))

    assert result["data"]["daily_supply_charge"] == new_charge
    assert flow.config_entry.data["daily_supply_charge"] == new_charge
    assert flow.config_entry.data["optimization_provider"] == "native"
    assert daily_cost.configured_supply_charge(flow.config_entry, datetime(2026, 11, 20)) == new_charge


def test_optimization_options_use_one_grouped_form_without_stale_replay():
    source = CONFIG_FLOW_PATH.read_text()
    menu = _options_flow_method("async_step_optimization", implementation=False)
    implementation = _options_flow_method("_async_step_optimization")
    section_handler = _options_flow_method("_async_optimization_section")
    menu_source = ast.get_source_segment(source, menu)
    implementation_source = ast.get_source_segment(source, implementation)
    section_handler_source = ast.get_source_segment(source, section_handler)

    assert menu_source is not None
    assert implementation_source is not None
    assert section_handler_source is not None
    assert '_async_optimization_section("optimization", user_input)' in menu_source

    refresh_index = section_handler_source.index(
        "await self._async_step_optimization(None"
    )
    merge_index = section_handler_source.index("merge_optimization_section_input(")
    assert refresh_index < merge_index
    assert "current_form_values: dict[str, Any]" in implementation_source
    for section in (
        "core_goals",
        "reserve_controls",
        "battery_forecast_inputs",
        "backup_v2x",
        "grid_charging",
        "battery_export",
        "site_dispatch",
        "ai_explanations",
    ):
        assert f'"{section}": {{' in implementation_source
    assert "if marker.schema in allowed_fields" in implementation_source
    assert "visible_fields.update(marker.schema for marker in section_schema)" in implementation_source
    assert "self._optimization_visible_fields = visible_fields" in implementation_source
    assert "section(" in implementation_source
    assert (
        "self._optimization_submitted_fields = set(visible_fields)"
        in section_handler_source
    )
    assert "all_live_settings = {" in implementation_source
    forecast_fields = implementation_source.split('"battery_forecast_inputs": {', 1)[1].split(
        "},",
        1,
    )[0]
    assert "CONF_OPTIMIZATION_LOAD_ENTITY" in forecast_fields
    assert "CONF_OPTIMIZATION_PLANNED_EV_LOAD_ENTITY" in forecast_fields
    assert "CONF_OPTIMIZATION_EV_INTEGRATION" in forecast_fields
    reserve_fields = implementation_source.split('"reserve_controls": {', 1)[1].split(
        "},",
        1,
    )[0]
    assert "CONF_HARDWARE_BACKUP_RESERVE" in reserve_fields
    dispatch_fields = implementation_source.split('"site_dispatch": {', 1)[1].split(
        "},",
        1,
    )[0]
    assert "CONF_MONITORING_MODE" in dispatch_fields
    assert "live_settings = submitted_live_settings(" in implementation_source
    native_owner_block = implementation_source.split(
        "legacy aggregated optimizer form used to silently discard",
        1,
    )[1].split("entry_data =", 1)[0]
    for owner_field in (
        "CONF_HARDWARE_BACKUP_RESERVE",
        "CONF_OPTIMIZATION_BATTERY_CAPACITY_WH",
        "CONF_OPTIMIZATION_MAX_CHARGE_W",
        "CONF_OPTIMIZATION_MAX_DISCHARGE_W",
        "CONF_OPTIMIZATION_MAX_GRID_EXPORT_W",
        "CONF_OPTIMIZATION_MAX_GRID_IMPORT_W",
    ):
        assert owner_field in native_owner_block

    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        step = json.loads(path.read_text())["options"]["step"]["optimization"]
        assert set(step["sections"]) == {
            "core_goals",
            "reserve_controls",
            "battery_forecast_inputs",
            "backup_v2x",
            "grid_charging",
            "battery_export",
            "site_dispatch",
            "ai_explanations",
        }


def test_options_battery_system_selector_persists_and_routes_selection():
    source = CONFIG_FLOW_PATH.read_text()
    selector_method = _options_flow_method("async_step_battery_system")
    selector_source = ast.get_source_segment(source, selector_method)
    save_method = _options_flow_method("_save_battery_system_selection")
    save_source = ast.get_source_segment(source, save_method)
    route_method = _options_flow_method("_route_to_battery_options")
    route_source = ast.get_source_segment(source, route_method)

    assert selector_source is not None
    assert save_source is not None
    assert route_source is not None
    assert "BATTERY_SYSTEMS.items()" in selector_source
    assert "self._save_battery_system_selection(battery_system)" in selector_source
    assert "return await self._route_to_battery_options(battery_system)" in selector_source
    assert "new_data[CONF_BATTERY_SYSTEM] = battery_system" in save_source
    assert "new_options[CONF_BATTERY_SYSTEM] = battery_system" in save_source
    for target in (
        "async_step_tesla_connection",
        "async_step_sigenergy_connection",
        "async_step_sungrow_connection",
        "async_step_foxess_connection_options",
        "async_step_goodwe_connection_options",
        "async_step_alphaess_connection",
        "async_step_esy_sunhome_connection",
        "async_step_solax_battery_options",
        "async_step_saj_h2_connection",
        "async_step_fronius_reserva_connection",
        "async_step_neovolt_connection",
        "async_step_solaredge_connection",
        "async_step_anker_solix",
        "async_step_custom_battery",
    ):
        assert target in route_source


def test_battery_system_selection_only_opens_connection_when_method_changes():
    method = _options_flow_method("async_step_battery_system")
    module = ast.Module(body=[method], type_ignores=[])
    ast.fix_missing_locations(module)
    namespace = {
        "Any": object,
        "FlowResult": object,
        "CONF_BATTERY_SYSTEM": "battery_system",
        "BATTERY_SYSTEM_TESLA": "tesla",
        "DOMAIN": "power_sync",
    }
    exec(compile(module, str(CONFIG_FLOW_PATH), "exec"), namespace)

    class Flow:
        async_step_battery_system = namespace["async_step_battery_system"]

        def __init__(self):
            self.calls = []
            self.hass = SimpleNamespace(data={})
            self.config_entry = SimpleNamespace(entry_id="entry-a")

        def _effective_battery_system(self):
            return "tesla"

        def _save_battery_system_selection(self, battery_system):
            self.calls.append(("save", battery_system))

        async def _route_to_battery_options(self, battery_system):
            self.calls.append(("route", battery_system))
            return "connection"

        async def async_step_init(self):
            self.calls.append(("menu",))
            return "menu"

    flow = Flow()
    assert asyncio.run(flow.async_step_battery_system({"battery_system": "tesla"})) == "menu"
    assert flow.calls == [("menu",)]

    flow = Flow()
    assert asyncio.run(flow.async_step_battery_system({"battery_system": "sigenergy"})) == "connection"
    assert flow.calls == [("save", "sigenergy"), ("route", "sigenergy")]


def test_custom_battery_options_persist_custom_system_and_monitoring_mode():
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_custom_battery")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "CONF_BATTERY_SYSTEM: BATTERY_SYSTEM_CUSTOM" in method_source
    assert "CONF_OPTIMIZATION_PROVIDER: OPT_PROVIDER_POWERSYNC" in method_source
    assert "CONF_OPTIMIZATION_ENABLED: True" in method_source
    assert "CONF_MONITORING_MODE: True" in method_source
    assert "CONF_OPTIMIZATION_EV_INTEGRATION: False" in method_source
    assert "CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED: False" in method_source
    assert "CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED: False" in method_source
    assert "return self._save_connection_and_reload(updates)" in method_source


def test_options_optimization_uses_effective_battery_system():
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_optimization")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "battery_system = self._effective_battery_system()" in method_source
    assert "is_custom = battery_system == BATTERY_SYSTEM_CUSTOM" in method_source
    assert "if is_custom:\n                optimization_provider = OPT_PROVIDER_POWERSYNC" in method_source
    assert "if is_custom or is_sungrow_ihomemanager or tesla_electric.is_active(" in method_source
    assert "monitoring_mode = True" in method_source


def test_anker_and_alphaess_have_options_connection_pages():
    source = CONFIG_FLOW_PATH.read_text()
    anker_method = _options_flow_method("async_step_anker_solix")
    anker_source = ast.get_source_segment(source, anker_method)
    alphaess_method = _options_flow_method("async_step_alphaess_connection")
    alphaess_source = ast.get_source_segment(source, alphaess_method)

    assert anker_source is not None
    assert alphaess_source is not None
    assert "CONF_BATTERY_SYSTEM: BATTERY_SYSTEM_ANKER_SOLIX" in anker_source
    assert "ANKER_SOLIX_CONNECTION_TYPES.items()" in anker_source
    assert "AnkerSolixX1ModbusController" in anker_source
    assert "AnkerSolixEntityController" in anker_source
    assert "return self._save_connection_and_reload(updates)" in anker_source
    assert "CONF_BATTERY_SYSTEM: BATTERY_SYSTEM_ALPHAESS" in alphaess_source
    assert "AlphaESSController" in alphaess_source
    assert "AlphaESSCloudClient" in alphaess_source
    assert "CONF_ALPHAESS_CLOUD_APP_SECRET" in alphaess_source
    assert "return self._save_connection_and_reload(updates, option_updates)" in alphaess_source


def test_battery_system_options_labels_are_translated():
    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        data = json.loads(path.read_text())
        menu_options = data["options"]["step"]["init"]["menu_options"]
        battery_step = data["options"]["step"]["battery_system"]
        custom_step = data["options"]["step"]["custom_battery"]
        anker_step = data["options"]["step"]["anker_solix"]

        assert menu_options["battery_system"] == "Change battery / control method"
        assert menu_options["custom_battery"] == "Custom external controller"
        assert menu_options["anker_solix"] == "Anker Solix connection"
        assert menu_options["alphaess_connection"] == "AlphaESS connection"
        assert battery_step["data"]["battery_system"] == "Battery / control method"
        assert "primary battery" in battery_step["data_description"]["battery_system"]
        assert custom_step["data"]["custom_battery_level_entity"] == "Battery level sensor"
        assert custom_step["data"]["optimization_allow_grid_charge"] == "Allow optimiser to charge from grid"
        assert anker_step["data"]["anker_solix_connection_type"] == "Connection type"
        assert anker_step["data"]["anker_solix_max_discharge_kw"] == "Maximum discharge power"


def test_initial_config_flow_does_not_use_options_flow_get_option_helper():
    for node in _module_tree().body:
        if isinstance(node, ast.ClassDef) and node.name == "PowerSyncConfigFlow":
            get_option_calls = [
                item.lineno
                for item in ast.walk(node)
                if (
                    isinstance(item, ast.Call)
                    and isinstance(item.func, ast.Attribute)
                    and item.func.attr == "_get_option"
                    and isinstance(item.func.value, ast.Name)
                    and item.func.value.id == "self"
                )
            ]
            assert get_option_calls == []
            return

    raise AssertionError("PowerSyncConfigFlow class not found")


def test_solaredge_initial_flow_preserves_setup_defaults_locally():
    source = CONFIG_FLOW_PATH.read_text()
    method = _config_flow_method("async_step_solaredge")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "current_solaredge = user_input or self._solaredge_data" in method_source
    assert "current_solaredge.get(" in method_source
    assert "CONF_SOLAREDGE_HOST" in method_source
    assert "CONF_SOLAREDGE_PORT" in method_source
    assert "CONF_SOLAREDGE_SLAVE_ID" in method_source
    assert "CONF_SOLAREDGE_RATED_POWER_W" in method_source
    assert "CONF_SOLAREDGE_ENTITY_PREFIX" in method_source
    assert "CONF_SOLAREDGE_DC_CURTAILMENT_ENABLED" in method_source


def test_foxess_initial_flow_offers_cloud_only_backend():
    source = CONFIG_FLOW_PATH.read_text()
    method = _config_flow_method("async_step_foxess_connection")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "FOXESS_CONNECTION_CLOUD" in method_source
    assert "FoxESS Cloud API" in method_source
    assert "return await self.async_step_foxess_cloud()" in method_source


def test_foxess_initial_flow_offers_entity_bridge_backend():
    source = CONFIG_FLOW_PATH.read_text()
    method = _config_flow_method("async_step_foxess_connection")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "FOXESS_CONNECTION_ENTITY" in method_source
    assert "Entity bridge (foxess_modbus)" in method_source
    assert "return await self.async_step_foxess_entity()" in method_source


def test_foxess_entity_flow_validates_and_stores_bridge_fields():
    source = CONFIG_FLOW_PATH.read_text()
    method = _config_flow_method("async_step_foxess_entity")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "_foxess_modbus_entry_options" in method_source
    assert "_validate_foxess_entity_bridge" in method_source
    assert "CONF_FOXESS_ENTITY_CONFIG_ENTRY_ID" in method_source
    assert "CONF_FOXESS_ENTITY_PREFIX" in method_source
    assert "CONF_FOXESS_CONNECTION_TYPE: FOXESS_CONNECTION_ENTITY" in method_source


def test_foxess_options_flows_include_entity_bridge_fields():
    source = CONFIG_FLOW_PATH.read_text()
    for method_name in (
        "async_step_foxess_connection_options",
        "async_step_init_foxess",
    ):
        method = _options_flow_method(method_name)
        method_source = ast.get_source_segment(source, method)

        assert method_source is not None
        assert "FOXESS_CONNECTION_ENTITY" in method_source
        assert "_validate_foxess_entity_bridge" in method_source
        assert "CONF_FOXESS_ENTITY_CONFIG_ENTRY_ID" in method_source
        assert "CONF_FOXESS_ENTITY_PREFIX" in method_source


def test_foxess_cloud_initial_flow_requires_api_key_for_cloud_only():
    source = CONFIG_FLOW_PATH.read_text()
    method = _config_flow_method("async_step_foxess_cloud")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "cloud_required" in method_source
    assert "FOXESS_CONNECTION_CLOUD" in method_source
    assert "client.get_device_list()" in method_source
    assert "len(devices) == 1" in method_source
    assert '"foxess_cloud_device_required"' in method_source
    assert '"foxess_cloud_required"' in method_source


def test_foxess_cloud_runtime_uses_battery_system_and_cloud_coordinator():
    init_source = (ROOT / "custom_components" / "power_sync" / "__init__.py").read_text()

    assert "CONF_BATTERY_SYSTEM) == BATTERY_SYSTEM_FOXESS" in init_source
    assert "FOXESS_CONNECTION_CLOUD" in init_source
    assert "FoxESSCloudEnergyCoordinator" in init_source
    assert "Initializing FoxESS Cloud coordinator" in init_source


def test_foxess_entity_runtime_uses_battery_system_and_entity_coordinator():
    init_source = (ROOT / "custom_components" / "power_sync" / "__init__.py").read_text()

    assert "CONF_BATTERY_SYSTEM) == BATTERY_SYSTEM_FOXESS" in init_source
    assert "FOXESS_CONNECTION_ENTITY" in init_source
    assert "FoxESSEntityEnergyCoordinator" in init_source
    assert "Initializing FoxESS entity bridge coordinator" in init_source


def test_goodwe_flow_exposes_explicit_ems_control_mode_selector():
    source = CONFIG_FLOW_PATH.read_text()

    for method_name in (
        "async_step_goodwe_connection",
        "async_step_goodwe_connection_options",
        "async_step_init_goodwe",
    ):
        method = (
            _config_flow_method(method_name)
            if method_name == "async_step_goodwe_connection"
            else _options_flow_method(method_name)
        )
        method_source = ast.get_source_segment(source, method)

        assert method_source is not None
        assert "CONF_GOODWE_EMS_CONTROL_MODE" in method_source
        assert "goodwe_ems_control_options()" in method_source
        assert "validate_goodwe_ems_control_mode" in method_source
        assert "resolve_goodwe_ems_entity_prefix" in method_source
        assert "GOODWE_EMS_CONTROL_ENTITY" in method_source


def test_goodwe_direct_profile_preserves_an_explicit_legacy_entity_relay():
    """#20: saving the profile page must not silently change EMS ownership."""
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_battery_connection_profile")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    direct_branch = method_source[
        method_source.index('elif profile.profile_id == "goodwe_direct":'):
    ]
    assert "current_ems_mode = self._get_option(" in direct_branch
    assert "current_ems_prefix = self._get_option(" in direct_branch
    assert "current_ems_mode == GOODWE_EMS_CONTROL_ENTITY" in direct_branch
    assert "updates[CONF_GOODWE_EMS_ENTITY_PREFIX] = current_ems_prefix" in direct_branch


def test_goodwe_runtime_auto_uses_entity_prefix_for_tcp_control():
    init_source = (
        ROOT / "custom_components" / "power_sync" / "__init__.py"
    ).read_text()

    assert "CONF_GOODWE_EMS_CONTROL_MODE" in init_source
    assert "GOODWE_EMS_CONTROL_ENTITY" in init_source
    assert "configured_ems_prefix" in init_source
    assert "goodwe_ems_control_mode is None" in init_source
    assert "goodwe_protocol == \"tcp\"" in init_source
    assert "DEFAULT_GOODWE_PORT_TCP" in init_source
    assert "_resolve_goodwe_ems_entity_prefix" in init_source


def test_goodwe_runtime_auto_uses_entity_telemetry_for_tcp():
    init_source = (
        ROOT / "custom_components" / "power_sync" / "__init__.py"
    ).read_text()

    assert "_resolve_goodwe_entity_telemetry_prefix" in init_source
    assert "GoodWe TCP setup detected telemetry entity prefix" in init_source
    assert "entity_telemetry_prefix=goodwe_entity_telemetry_prefix" in init_source
    assert "goodwe_protocol == \"tcp\"" in init_source
    assert "DEFAULT_GOODWE_PORT_TCP" in init_source


def test_goodwe_connection_flow_accepts_tcp_entity_telemetry_before_direct_probe():
    source = CONFIG_FLOW_PATH.read_text()
    method = _config_flow_method("async_step_goodwe_connection")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "resolve_goodwe_entity_telemetry_prefix" in method_source
    assert "if entity_telemetry_prefix" in method_source
    assert "else await test_goodwe_connection" in method_source


class _GoodWeStates:
    def __init__(self, entity_ids: list[str]) -> None:
        self._entity_ids = set(entity_ids)

    def async_entity_ids(self, domain: str | None = None) -> list[str]:
        return sorted(
            entity_id
            for entity_id in self._entity_ids
            if domain is None or entity_id.startswith(f"{domain}.")
        )

    def get(self, entity_id: str):
        return object() if entity_id in self._entity_ids else None


class _GoodWeHass:
    def __init__(self, entity_ids: list[str]) -> None:
        self.states = _GoodWeStates(entity_ids)


def _goodwe_prefix_namespace() -> dict[str, object]:
    function_names = {
        "validate_goodwe_ems_entity_prefix",
        "_goodwe_ems_prefix_exists",
        "_goodwe_ems_prefix_candidates",
        "resolve_goodwe_ems_entity_prefix",
        "resolve_goodwe_ems_control_mode",
        "resolve_goodwe_ems_control_mode_for_protocol",
    }
    functions = [
        node
        for node in _module_tree().body
        if isinstance(node, ast.FunctionDef) and node.name in function_names
    ]
    module = ast.Module(body=functions, type_ignores=[])
    ast.fix_missing_locations(module)
    namespace = {
        "HomeAssistant": object,
        "_LOGGER": type(
            "_Logger",
            (),
            {"warning": staticmethod(lambda *args, **kwargs: None)},
        ),
        "GOODWE_EMS_CONTROL_DIRECT": "direct",
        "GOODWE_EMS_CONTROL_ENTITY": "entity",
    }
    exec(compile(module, str(CONFIG_FLOW_PATH), "exec"), namespace)
    return namespace


def test_goodwe_ems_prefix_auto_detects_goodwe_when_typed_prefix_is_stale():
    namespace = _goodwe_prefix_namespace()
    resolve_prefix = namespace["resolve_goodwe_ems_entity_prefix"]
    validate_prefix = namespace["validate_goodwe_ems_entity_prefix"]
    hass = _GoodWeHass(
        [
            "select.goodwe_ems_mode",
            "number.goodwe_ems_power_limit",
        ]
    )

    resolved = resolve_prefix(hass, "goodwe_esa")

    assert resolved == "goodwe"
    assert validate_prefix(hass, resolved) is None


def test_goodwe_ems_prefix_keeps_typed_prefix_when_pair_exists():
    namespace = _goodwe_prefix_namespace()
    resolve_prefix = namespace["resolve_goodwe_ems_entity_prefix"]
    hass = _GoodWeHass(
        [
            "select.goodwe_esa_ems_mode",
            "number.goodwe_esa_ems_power_limit",
            "select.goodwe_ems_mode",
            "number.goodwe_ems_power_limit",
        ]
    )

    assert resolve_prefix(hass, "goodwe_esa") == "goodwe_esa"


def test_goodwe_tcp_control_mode_prefers_detected_ems_entities():
    namespace = _goodwe_prefix_namespace()
    resolve_mode = namespace["resolve_goodwe_ems_control_mode_for_protocol"]
    resolve_prefix = namespace["resolve_goodwe_ems_entity_prefix"]
    hass = _GoodWeHass(
        [
            "select.goodwe_esa_ems_mode",
            "number.goodwe_esa_ems_power_limit",
        ]
    )

    prefix = resolve_prefix(hass, "")

    assert prefix == "goodwe_esa"
    assert resolve_mode(hass, "direct", "", "tcp") == "entity"
    assert resolve_mode(hass, "direct", "", "udp") == "direct"


def test_sungrow_options_flow_removes_retired_dual_config():
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_sungrow_connection")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "new_options = dict(self.config_entry.options)" in method_source
    assert "self._remove_legacy_sungrow_dual_options(new_data, new_options)" in method_source
    assert "return self.async_create_entry(title=\"\", data=new_options)" in method_source
    assert "CONF_SUNGROW_HOST_2" not in method_source
    assert "CONF_SUNGROW_BATTERY_CAPACITY_2" not in method_source


def test_sungrow_options_support_telemetry_only_ihomemanager_forwarding():
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_sungrow_connection")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "CONF_SUNGROW_CONNECTION_TYPE" in method_source
    assert "SUNGROW_CONNECTION_TYPES.items()" in method_source
    assert "SUNGROW_CONNECTION_IHOMEMANAGER" in method_source
    assert "int(sungrow_port) not in (503, 504)" in method_source
    assert "new_data[CONF_MONITORING_MODE] = True" in method_source
    assert "new_options[CONF_MONITORING_MODE] = True" in method_source
    assert "await async_prepare_monitoring_handoff(" in method_source


def test_sungrow_init_options_clean_up_control_before_ihomemanager_switch():
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_init_sungrow")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "SUNGROW_CONNECTION_IHOMEMANAGER" in method_source
    assert "new_data[CONF_MONITORING_MODE] = True" in method_source
    assert "new_options[CONF_MONITORING_MODE] = True" in method_source
    assert "await async_prepare_monitoring_handoff(" in method_source
    assert method_source.index(
        "await async_prepare_monitoring_handoff("
    ) < method_source.index(
        "self.hass.config_entries.async_update_entry("
    )


def test_sungrow_dual_setup_is_not_used_at_runtime():
    source = CONFIG_FLOW_PATH.read_text()
    init_method = _options_flow_method("async_step_init_sungrow")
    init_source = ast.get_source_segment(source, init_method)
    runtime_source = (
        ROOT / "custom_components" / "power_sync" / "__init__.py"
    ).read_text()

    assert init_source is not None
    assert "CONF_SUNGROW_HOST_2" not in init_source
    assert "DualSungrowCoordinator" not in runtime_source
    assert "sungrow_coordinator_2" not in runtime_source


def test_sungrow_curtailment_options_expose_ac_inverter_path():
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_curtailment_options")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    sungrow_branch = method_source[
        method_source.index("elif is_sungrow:") : method_source.index(
            "elif is_tesla:"
        )
    ]

    assert "CONF_AC_INVERTER_CURTAILMENT_ENABLED" in sungrow_branch
    assert "return await self.async_step_inverter_brand()" in sungrow_branch


def test_custom_tariff_export_rates_allow_negative_values():
    source = CONFIG_FLOW_PATH.read_text()
    custom_method = _options_flow_method("async_step_custom_tariff_options")
    period_method = _options_flow_method("async_step_tariff_period_options")
    custom_source = ast.get_source_segment(source, custom_method)
    period_source = ast.get_source_segment(source, period_method)

    assert custom_source is not None
    assert period_source is not None

    assert 'vol.Required("fit_rate", default=default_fit)' in custom_source
    assert "min=-100, max=100" in custom_source
    assert 'vol.Required("export_rate", default=5)' in period_source
    assert "min=-100, max=200" in period_source
    assert "Default export earnings" in STRINGS_PATH.read_text()
    assert "Use a negative value when you pay to export" in TRANSLATIONS_PATH.read_text()


def test_custom_tariff_period_summaries_show_exactly_two_rate_decimals():
    """Initial and options summaries format import/export rates consistently."""
    source = CONFIG_FLOW_PATH.read_text()
    initial_source = ast.get_source_segment(
        source,
        _config_flow_method("async_step_tariff_period"),
    )
    options_source = ast.get_source_segment(
        source,
        _options_flow_method("async_step_tariff_period_options"),
    )

    assert initial_source is not None
    assert options_source is not None
    assert "rate_precision = 2" in initial_source
    assert "rate_precision = 2" in options_source
    assert "period['export_rate'] * 100:.2f" in initial_source
    assert "p['export_rate'] * 100:.2f" in options_source
    assert ".1f" not in initial_source[initial_source.index("added_desc") :]
    assert ".0f" not in options_source[options_source.index("added_desc") :]

    # Display precision must not alter the selector's provider-specific input
    # step or the existing major-unit conversion/storage paths.
    for method_source in (initial_source, options_source):
        assert "rate_step = 0.01 if is_agl else 0.1" in method_source
        assert 'user_input.get("import_rate", 45) / 100' in method_source
        assert 'user_input.get("export_rate", 5) / 100' in method_source


def test_custom_tariff_options_preserve_saved_explicit_periods_on_reopen():
    source = CONFIG_FLOW_PATH.read_text()
    options_method = _options_flow_method("async_step_custom_tariff_options")
    helper_method = _options_flow_method("_custom_tariff_periods")
    options_source = ast.get_source_segment(source, options_method)
    helper_source = ast.get_source_segment(source, helper_method)

    assert options_source is not None
    assert helper_source is not None
    assert "self._tariff_periods = self._custom_tariff_periods(" in options_source
    assert "self._tariff_periods = []" not in options_source

    namespace: dict[str, object] = {}
    exec(textwrap.dedent(helper_source).replace("@staticmethod\n", ""), namespace)
    recover = namespace["_custom_tariff_periods"]
    recovered = recover(
        {
            "power_sync_explicit_periods": [
                {"name": "PEAK", "start": 16, "end": 17, "days": "weekdays", "import_rate": 0.4, "export_rate": 0.1},
                {"name": "PEAK", "start": 17, "end": 20, "days": "weekdays", "import_rate": 0.5, "export_rate": 0.1},
            ],
            "seasons": {
                "All Year": {
                    "tou_periods": {
                        "PEAK_1": [
                            {"fromDayOfWeek": 1, "toDayOfWeek": 5, "fromHour": 16, "toHour": 17}
                        ],
                        "PEAK_2": [
                            {"fromDayOfWeek": 1, "toDayOfWeek": 5, "fromHour": 17, "toHour": 20}
                        ],
                        "OFF_PEAK": [
                            {"fromDayOfWeek": 0, "toDayOfWeek": 6, "fromHour": 0, "toHour": 16}
                        ],
                    }
                }
            },
            "energy_charges": {"All Year": {"PEAK_1": 0.4, "PEAK_2": 0.5, "OFF_PEAK": 0.2}},
            "sell_tariff": {"energy_charges": {"All Year": {"PEAK_1": 0.1, "PEAK_2": 0.1, "OFF_PEAK": 0.05}}},
        }
    )

    assert recovered == [
        {"name": "PEAK", "start": 16, "end": 17, "days": "weekdays", "import_rate": 0.4, "export_rate": 0.1},
        {"name": "PEAK", "start": 17, "end": 20, "days": "weekdays", "import_rate": 0.5, "export_rate": 0.1},
    ]

    seasonal = recover(
        {
            "power_sync_explicit_periods": [
                {"name": "PEAK", "season": "High Season", "start": 16, "end": 20, "days": "weekdays", "import_rate": 0.68, "export_rate": 0.05},
                {"name": "PEAK", "season": "Low Season", "start": 16, "end": 20, "days": "weekdays", "import_rate": 0.47, "export_rate": 0.05},
            ],
            "seasons": {
                "High Season": {
                    "fromMonth": 11,
                    "toMonth": 3,
                    "tou_periods": {
                        "PEAK": [
                            {"fromDayOfWeek": 1, "toDayOfWeek": 5, "fromHour": 16, "toHour": 20}
                        ],
                        "OFF_PEAK": [
                            {"fromDayOfWeek": 0, "toDayOfWeek": 6, "fromHour": 0, "toHour": 16}
                        ],
                    },
                },
                "Low Season": {
                    "fromMonth": 4,
                    "toMonth": 10,
                    "tou_periods": {
                        "PEAK": [
                            {"fromDayOfWeek": 1, "toDayOfWeek": 5, "fromHour": 16, "toHour": 20}
                        ],
                        "OFF_PEAK": [
                            {"fromDayOfWeek": 0, "toDayOfWeek": 6, "fromHour": 0, "toHour": 16}
                        ],
                    },
                },
            },
            "energy_charges": {
                "High Season": {"PEAK": 0.68, "OFF_PEAK": 0.21},
                "Low Season": {"PEAK": 0.47, "OFF_PEAK": 0.21},
            },
            "sell_tariff": {"energy_charges": {
                "High Season": {"PEAK": 0.05, "OFF_PEAK": 0.05},
                "Low Season": {"PEAK": 0.05, "OFF_PEAK": 0.05},
            }},
        }
    )
    assert seasonal == [
        {
            "name": "PEAK",
            "season": "High Season",
            "start": 16,
            "end": 20,
            "days": "weekdays",
            "import_rate": 0.68,
            "export_rate": 0.05,
        },
        {
            "name": "PEAK",
            "season": "Low Season",
            "start": 16,
            "end": 20,
            "days": "weekdays",
            "import_rate": 0.47,
            "export_rate": 0.05,
        },
    ]


def test_custom_tariff_options_round_trip_full_coverage_agl_periods():
    """Reopening a full AGL tariff must not hide explicit off-peak rows."""
    source = CONFIG_FLOW_PATH.read_text()
    builder_source = ast.get_source_segment(
        source,
        _config_flow_method("_build_tariff_from_periods"),
    )
    recover_source = ast.get_source_segment(
        source,
        _options_flow_method("_custom_tariff_periods"),
    )

    assert builder_source is not None
    assert recover_source is not None
    builder_namespace = {
        "normalize_currency": lambda value, fallback: value or fallback,
        "currency_for_provider": lambda provider, hass: "AUD",
        "DEFAULT_AGL_BATTERY_REWARDS_PEAK_EXPORT_RATE": 28.0,
        "DEFAULT_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE": 3.0,
    }
    exec(textwrap.dedent(builder_source), builder_namespace)
    recover_namespace: dict[str, object] = {"Any": object}
    exec(textwrap.dedent(recover_source).replace("@staticmethod\n", ""), recover_namespace)
    build = builder_namespace["_build_tariff_from_periods"]
    recover = recover_namespace["_custom_tariff_periods"]
    periods = [
        {"name": "PEAK", "start": 16, "end": 20, "days": "all_days", "import_rate": 0.42416, "export_rate": 0.03},
        {"name": "SHOULDER", "start": 10, "end": 14, "days": "all_days", "import_rate": 0.1111, "export_rate": 0.03},
        {"name": "OFF_PEAK", "start": 20, "end": 10, "days": "weekdays", "import_rate": 0.3212, "export_rate": 0.03},
        {"name": "OFF_PEAK", "start": 14, "end": 16, "days": "weekdays", "import_rate": 0.3212, "export_rate": 0.03},
        {"name": "OFF_PEAK", "start": 14, "end": 10, "days": "weekends", "import_rate": 0.3212, "export_rate": 0.03},
    ]
    context = type(
        "TariffContext",
        (),
        {
            "_tariff_offpeak_rate": 0.3212,
            "_tariff_fit_rate": 0.03,
            "_tariff_plan_name": "AGL Battery Rewards",
            "_selected_electricity_provider": "other",
            "_tariff_currency": "AUD",
            "hass": None,
        },
    )()

    saved = build(context, periods)
    assert saved["power_sync_explicit_periods"] == periods
    assert recover(saved) == periods

    # The published v2.12.1217 format had no metadata. Its explicit full-
    # coverage OFF_PEAK ranges must still be recovered rather than discarded.
    legacy_saved = dict(saved)
    legacy_saved.pop("power_sync_explicit_periods")
    assert recover(legacy_saved) == periods

    # A genuinely generated legacy OFF_PEAK must remain hidden in the editor.
    generated = build(context, periods[:2])
    generated.pop("power_sync_explicit_periods")
    assert recover(generated) == periods[:2]

    all_offpeak = build(context, [])
    all_offpeak.pop("power_sync_explicit_periods")
    assert recover(all_offpeak) == []


def test_agl_custom_tariff_rates_preserve_hundredths_of_a_cent():
    source = CONFIG_FLOW_PATH.read_text()
    agl_setup = ast.get_source_segment(
        source,
        _config_flow_method("async_step_agl"),
    )
    agl_options = ast.get_source_segment(
        source,
        _options_flow_method("async_step_agl_options"),
    )
    initial_custom = ast.get_source_segment(
        source,
        _config_flow_method("async_step_custom_tariff"),
    )
    initial_period = ast.get_source_segment(
        source,
        _config_flow_method("async_step_tariff_period"),
    )
    options_custom_method = _options_flow_method(
        "async_step_custom_tariff_options"
    )
    options_custom = ast.get_source_segment(source, options_custom_method)
    options_period = ast.get_source_segment(
        source,
        _options_flow_method("async_step_tariff_period_options"),
    )

    assert agl_setup is not None
    assert agl_options is not None
    assert initial_custom is not None
    assert initial_period is not None
    assert options_custom is not None
    assert options_period is not None

    for method_source in (
        initial_custom,
        initial_period,
        options_custom,
        options_period,
    ):
        assert "rate_step = 0.01 if is_agl else 0.1" in method_source

    class _Field:
        def __init__(self, name: str, default: object = None) -> None:
            self.name = name
            self.default = default

    class _Vol:
        @staticmethod
        def Required(name: str, default: object = None) -> _Field:
            return _Field(name, default)

        Optional = Required

        @staticmethod
        def Schema(fields: dict) -> dict:
            return fields

    class _Store:
        @staticmethod
        def get_custom_tariff() -> dict:
            base = {
                "name": "AGL Battery Rewards",
                "energy_charges": {
                    "All Year": {
                        "OFF_PEAK": 0.40,
                        "OFF_PEAK_AUTO": 0.0663,
                    }
                },
                "sell_tariff": {
                    "energy_charges": {
                        "All Year": {
                            "OFF_PEAK": 0.03,
                            "OFF_PEAK_AUTO": 0.03,
                        }
                    }
                },
            }
            return {
                "name": "AGL Battery Rewards",
                "energy_charges": {
                    "All Year": {
                        "OFF_PEAK_AGL_REWARD": 0.40,
                        "OFF_PEAK_AUTO": 0.0663,
                    }
                },
                "sell_tariff": {
                    "energy_charges": {
                        "All Year": {
                            "OFF_PEAK_AGL_REWARD": 0.28,
                            "OFF_PEAK_AUTO": 0.03,
                        }
                    }
                },
                "agl_base_tariff": base,
            }

    class _OptionsFlow:
        _provider = "agl"
        hass = SimpleNamespace(
            data={"power_sync": {"entry": {"automation_store": _Store()}}}
        )

        @staticmethod
        def _get_option(name: str, default: object) -> object:
            return default

        @staticmethod
        def _selector_unit() -> str:
            return "c/kWh"

        @staticmethod
        def async_show_form(**kwargs: object) -> dict:
            return kwargs

        async def async_step_tariff_period_options(self) -> dict:
            return {"type": "next"}

    selector_config = lambda **kwargs: SimpleNamespace(**kwargs)
    selector = lambda config: config
    namespace = {
        "Any": object,
        "FlowResult": object,
        "DOMAIN": "power_sync",
            "CONF_ELECTRICITY_PROVIDER": "electricity_provider",
            "CONF_GLOBIRD_PLAN": "globird_plan",
            "GLOBIRD_PLAN_NOT_ZEROHERO": "not_zerohero",
            "GLOBIRD_PLAN_FOUR4FREE_CUSTOM": "four4free_custom",
            "CONF_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE": (
            "agl_battery_rewards_offpeak_export_rate"
        ),
        "DEFAULT_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE": 3.0,
        "NumberSelectorConfig": selector_config,
        "NumberSelector": selector,
        "TextSelectorConfig": selector_config,
        "TextSelector": selector,
        "SelectSelectorConfig": selector_config,
        "SelectSelector": selector,
        "BooleanSelector": lambda: object(),
        "TextSelectorType": SimpleNamespace(TEXT="text"),
        "SelectSelectorMode": SimpleNamespace(DROPDOWN="dropdown"),
        "NumberSelectorMode": SimpleNamespace(BOX="box"),
        "SelectOptionDict": lambda **kwargs: kwargs,
        "vol": _Vol,
    }
    # Exercise each named field instead of counting selector declarations:
    # optional seasonal import rates add fields without changing precision.
    constants = ast.parse(CONST_PATH.read_text())
    rate_names = {
        "CONF_AGL_SUMMER_OFFPEAK_IMPORT_RATE",
        "CONF_AGL_SUMMER_PEAK_IMPORT_RATE",
        "CONF_AGL_WINTER_OFFPEAK_IMPORT_RATE",
        "CONF_AGL_WINTER_PEAK_IMPORT_RATE",
        "CONF_AGL_BATTERY_REWARDS_PEAK_EXPORT_RATE",
        "CONF_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE",
        "CONF_DAILY_SUPPLY_CHARGE",
        "CONF_MONTHLY_SUPPLY_CHARGE",
    }
    constant_names = rate_names | {
        "CONF_AGL_IMPORT_SCHEDULE",
        "AGL_IMPORT_SCHEDULE_MANUAL",
        "AGL_IMPORT_SCHEDULE_AUSGRID_SEASONAL",
        "AGL_IMPORT_SCHEDULES",
        "DEFAULT_AGL_BATTERY_REWARDS_PEAK_EXPORT_RATE",
        "DEFAULT_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE",
    }
    assignments = [
        node for node in constants.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id in constant_names for target in node.targets)
    ]
    exec(compile(ast.Module(body=assignments, type_ignores=[]), str(CONST_PATH), "exec"), namespace)

    class _RateFlow(_OptionsFlow):
        @staticmethod
        def _selector_unit(kind=None):
            return {"daily": "c/day", "monthly": "c/month"}.get(kind, "c/kWh")

        @staticmethod
        def _get_option(name, default=None):
            # A saved rate with hundredths must survive reopening options.
            return 6.63 if name in {namespace[key] for key in rate_names} else default

    for method_source, name in (
        (agl_setup, "async_step_agl"),
        (agl_options, "async_step_agl_options"),
    ):
        exec(textwrap.dedent(method_source), namespace)
        result = asyncio.run(namespace[name](_RateFlow()))
        fields = {field.name: (field.default, selector) for field, selector in result["data_schema"].items()}
        for constant in rate_names:
            key = namespace[constant]
            default, config = fields[key]
            assert config.step == 0.01, (name, key)
            if name == "async_step_agl_options":
                assert default == 6.63, key

    executable_source = textwrap.dedent(options_custom).replace(
        "from .const import DOMAIN",
        "DOMAIN = 'power_sync'",
    )
    exec(executable_source, namespace)

    result = asyncio.run(
        namespace["async_step_custom_tariff_options"](_OptionsFlow())
    )
    schema = result["data_schema"]
    offpeak_field = next(
        field
        for field in schema
        if isinstance(field, _Field) and field.name == "offpeak_rate"
    )

    assert offpeak_field.default == 6.63
    assert schema[offpeak_field].step == 0.01


def test_custom_tariff_periods_can_remove_one_selected_saved_period():
    source = CONFIG_FLOW_PATH.read_text()
    helper_method = _config_flow_method("_pop_tariff_period")
    initial_method = _config_flow_method("async_step_tariff_period")
    options_method = _options_flow_method("async_step_tariff_period_options")
    helper_source = ast.get_source_segment(source, helper_method)
    initial_source = ast.get_source_segment(source, initial_method)
    options_source = ast.get_source_segment(source, options_method)

    assert helper_source is not None
    assert initial_source is not None
    assert options_source is not None

    namespace: dict[str, object] = {}
    exec(textwrap.dedent(helper_source).replace("@staticmethod\n", ""), namespace)
    remove = namespace["_pop_tariff_period"]
    periods = [
        {"name": "PEAK", "start": 16, "end": 17},
        {"name": "PEAK", "start": 16, "end": 20},
        {"name": "PEAK", "start": 17, "end": 21},
    ]

    assert remove(periods, "1") == {"name": "PEAK", "start": 16, "end": 20}
    assert periods == [
        {"name": "PEAK", "start": 16, "end": 17},
        {"name": "PEAK", "start": 17, "end": 21},
    ]
    assert remove(periods, "invalid") is None
    assert remove(periods, "-1") is None
    assert remove(periods, "2") is None
    assert periods == [
        {"name": "PEAK", "start": 16, "end": 17},
        {"name": "PEAK", "start": 17, "end": 21},
    ]

    assert 'vol.Optional("remove_period", default="none")' in initial_source
    assert "self._pop_tariff_period(" in initial_source
    assert 'vol.Optional("remove_period", default="none")' in options_source
    assert "PowerSyncConfigFlow._pop_tariff_period(" in options_source
    removal_start = options_source.index('if remove_period != "none":')
    removal_branch = options_source[
        removal_start : options_source.index("try:", removal_start)
    ]
    assert "await self._save_custom_tariff(custom_tariff)" in removal_branch

    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        content = json.loads(path.read_text())
        assert (
            content["config"]["step"]["tariff_period"]["data"]["remove_period"]
            == "Remove a period"
        )
        assert (
            content["options"]["step"]["tariff_period_options"]["data"][
                "remove_period"
            ]
            == "Remove a period"
        )


def test_custom_tariff_options_removal_persists_without_adding_default_period():
    source = CONFIG_FLOW_PATH.read_text()
    options_method = _options_flow_method("async_step_tariff_period_options")
    options_source = ast.get_source_segment(source, options_method)

    assert options_source is not None
    namespace = {
        "Any": object,
        "CONF_ELECTRICITY_PROVIDER": "electricity_provider",
        "FlowResult": dict,
        "PowerSyncConfigFlow": type(
            "PowerSyncConfigFlow",
            (),
            {
                "_pop_tariff_period": staticmethod(
                    lambda periods, selection: periods.pop(int(selection))
                    if str(selection).isdigit()
                    and 0 <= int(selection) < len(periods)
                    else None
                )
            },
        ),
    }
    executable_source = textwrap.dedent(options_source).replace(
        "        from .const import DOMAIN\n",
        '        DOMAIN = "power_sync"\n',
    )
    exec(executable_source, namespace)
    remove_period = namespace["async_step_tariff_period_options"]

    class FakeOptionsFlow:
        _provider = "other"
        _tariff_periods = [
            {
                "name": "PEAK",
                "start": 16,
                "end": 20,
                "days": "all_days",
                "import_rate": 0.42,
                "export_rate": 0.05,
            }
        ]

        def __init__(self) -> None:
            self.saved_periods: list[list[dict]] = []

        def _get_option(self, key: str, default: object) -> object:
            return default

        def _build_tariff_from_periods_compat(self, periods: list[dict]) -> dict:
            return {"periods": [dict(period) for period in periods]}

        async def _save_custom_tariff(self, tariff: dict) -> None:
            self.saved_periods.append(tariff["periods"])

        async def async_step_tariff_period_options(self) -> dict:
            return {"type": "form"}

    flow = FakeOptionsFlow()
    result = asyncio.run(remove_period(flow, {"remove_period": "0"}))

    assert result == {"type": "form"}
    assert flow._tariff_periods == []
    assert flow.saved_periods == [[]]


def test_tesla_curtailment_options_expose_powerwall_offgrid_fallback():
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_curtailment_options")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    tesla_branch = method_source[
        method_source.index("elif is_tesla:\n                # Tesla") : method_source.index(
            "# No AC inverter - route to weather options"
        )
    ]
    tesla_schema_branch = method_source[
        method_source.index("if is_tesla:\n            # Tesla Powerwall")
        : method_source.index("return self.async_show_form")
    ]

    assert "CONF_POWERWALL_OFFGRID_AS_CURTAILMENT" in tesla_branch
    assert "CONF_POWERWALL_OFFGRID_AS_CURTAILMENT" in tesla_schema_branch
    assert "CONF_AC_INVERTER_CURTAILMENT_ENABLED" in method_source
    assert "battery_system = self._get_option(" in method_source
    assert "is_tesla = battery_system == BATTERY_SYSTEM_TESLA" in method_source


def test_non_tesla_curtailment_options_do_not_expose_powerwall_controls():
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_curtailment_options")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    non_tesla_submit_branch = method_source[
        method_source.index("else:\n                ac_enabled = user_input.get(")
        : method_source.index("# Build schema based on battery system")
    ]

    assert "CONF_POWERWALL_OFFGRID_AS_CURTAILMENT] = False" in non_tesla_submit_branch
    assert "battery_system = self._get_option(" in method_source
    assert "is_tesla = battery_system == BATTERY_SYSTEM_TESLA" in method_source
    assert "if is_tesla:\n            # Tesla Powerwall" in method_source
    assert "else:\n                ac_enabled = user_input.get(" in method_source
    assert "else:\n            # Tesla" not in method_source


def test_disabling_curtailment_restores_owned_inverter_limits():
    source = CONFIG_FLOW_PATH.read_text()
    restore_method = _options_flow_method("_restore_export_rule")
    restore_source = ast.get_source_segment(source, restore_method)
    helper_method = _options_flow_method("_restore_owned_curtailment_limits")
    helper_source = ast.get_source_segment(source, helper_method)

    assert restore_source is not None
    assert helper_source is not None
    assert "await self._restore_owned_curtailment_limits()" in restore_source
    assert "battery_system != BATTERY_SYSTEM_TESLA" in restore_source

    for state_key in (
        "sigenergy_curtailment_state",
        "alphaess_curtailment_state",
        "goodwe_curtailment_state",
        "foxess_curtailment_state",
        "solaredge_curtailment_state",
        "sungrow_curtailment_state",
        "inverter_last_state",
    ):
        assert state_key in helper_source

    assert "_last_sigenergy_curtailment_reapply" in helper_source
    assert "_last_goodwe_curtailment_reapply" in helper_source
    assert "restore_when_state_lost: bool = False" in helper_source
    assert "not was_curtailed and not restore_when_state_lost" in helper_source
    assert '"GoodWe",' in helper_source
    assert "restore_when_state_lost=True" in helper_source
    assert "_last_foxess_curtailment_reapply" in helper_source
    assert "sungrow_coord.set_export_limit(None)" in helper_source
    assert 'entry_data["sungrow_power_limit_w"] = None' in helper_source
    assert 'entry_data["inverter_power_limit_w"] = None' in helper_source


def test_powerwall_offgrid_fallback_toggle_is_translated():
    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        data = json.loads(path.read_text())
        step = data["options"]["step"]["curtailment_options"]

        assert (
            step["data"]["powerwall_offgrid_as_curtailment"]
            == "Enable Powerwall off-grid fallback"
        )
        assert (
            "temporarily island the Powerwall"
            in step["data_description"]["powerwall_offgrid_as_curtailment"]
        )


def test_direct_ac_inverter_menu_enables_runtime_polling():
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_inverter_config")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    menu_block = method_source[
        method_source.index('if getattr(self, "_from_menu", False):') :
        method_source.index("final_data[CONF_INVERTER_BRAND]")
    ]

    assert "CONF_AC_INVERTER_CURTAILMENT_ENABLED" in menu_block
    assert "True" in menu_block


def test_sungrow_hybrid_model_cannot_share_battery_modbus_endpoint():
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("async_step_inverter_config")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    conflict_index = method_source.index('errors["base"] = "sungrow_modbus_conflict"')
    conflict_block = method_source[conflict_index - 350 : conflict_index + 80]

    assert "inverter_model = user_input.get(CONF_INVERTER_MODEL)" in method_source
    assert 'not str(inverter_model or "").lower().startswith("sh")' not in conflict_block
    assert "inverter_host == sungrow_host" in conflict_block
    assert "inverter_port == sungrow_port" in conflict_block
    assert "inverter_slave_id == sungrow_slave_id" in conflict_block


def test_sungrow_ac_inverter_models_include_three_phase_sg_rt():
    const_source = (ROOT / "custom_components" / "power_sync" / "const.py").read_text()
    inverter_source = (
        ROOT / "custom_components" / "power_sync" / "inverters" / "sungrow.py"
    ).read_text()

    assert '"sg10rt": "SG10RT"' in const_source
    assert '"sg10rt": "sg10rs"' in inverter_source


def test_smart_optimization_setup_and_sectioned_options_labels_match():
    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        data = json.loads(path.read_text())
        config_step = data["config"]["step"]["ml_options"]
        options_step = data["options"]["step"]["optimization"]

        assert config_step["title"] == options_step["title"]
        assert "one screen" in options_step["description"]
        assert set(options_step["sections"]) == {
            "core_goals",
            "reserve_controls",
            "battery_forecast_inputs",
            "backup_v2x",
            "grid_charging",
            "battery_export",
            "site_dispatch",
            "ai_explanations",
        }
        assert config_step["data"] == options_step["data"]
        assert config_step["data_description"] == options_step["data_description"]


def test_smart_optimization_sections_have_local_labels_and_descriptions():
    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        data = json.loads(path.read_text())
        step = data["options"]["step"]["optimization"]

        for section_name, section in step["sections"].items():
            fields = section.get("data", {})
            descriptions = section.get("data_description", {})
            assert fields, f"{path.name}: {section_name} has no local labels"
            assert set(fields) <= set(descriptions), (
                f"{path.name}: {section_name} is missing local descriptions"
            )

        ai_section = step["sections"]["ai_explanations"]
        assert set(ai_section["data"]) == {
            "optimization_ai_summary_provider",
            "optimization_ai_summary_api_key",
            "optimization_ai_summary_clear_api_key",
            "optimization_ai_summary_local_endpoint",
            "optimization_ai_summary_local_model",
            "optimization_ai_summary_local_timeout",
            "optimization_ai_summary_openrouter_model",
            "optimization_ai_summary_openai_model",
            "optimization_ai_summary_auto_refresh",
            "optimization_ai_summary_auto_refresh_interval",
        }
        assert "write-only" in ai_section["data_description"][
            "optimization_ai_summary_api_key"
        ].lower()
        assert "cannot change or execute" in ai_section["description"]


def test_smart_optimization_ai_key_uses_shared_write_only_settings_helper():
    source = CONFIG_FLOW_PATH.read_text()
    method = _options_flow_method("_async_step_optimization")
    method_source = ast.get_source_segment(source, method)

    assert method_source is not None
    assert "apply_ai_summary_settings(" in method_source
    assert "CONF_OPTIMIZATION_AI_SUMMARY_API_KEY" in method_source
    assert "TextSelectorType.PASSWORD" in method_source
    assert 'SelectOptionDict(value="openrouter", label="OpenRouter")' in method_source
    assert "CONF_OPTIMIZATION_AI_SUMMARY_OPENROUTER_MODEL" in method_source
    assert "default=current_ai_key" not in method_source
    assert 'errors={"base": "invalid_ai_summary_settings"}' in method_source


def test_config_and_options_flow_shared_text_matches():
    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        data = json.loads(path.read_text())
        config_steps = data["config"]["step"]
        option_steps = data["options"]["step"]

        for config_step_name, option_step_name in CONFIG_OPTION_TEXT_STEP_PAIRS:
            if config_step_name not in config_steps or option_step_name not in option_steps:
                continue
            config_step = config_steps[config_step_name]
            option_step = option_steps[option_step_name]

            for section in ("data", "data_description"):
                config_values = config_step.get(section, {})
                option_values = option_step.get(section, {})
                shared_keys = set(config_values) & set(option_values)

                for key in shared_keys:
                    assert option_values[key] == config_values[key], (
                        f"{path.name}: {config_step_name}->{option_step_name} "
                        f"{section}.{key}"
                    )


def test_optimization_enabled_toggle_is_translated_in_config_and_options():
    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        data = json.loads(path.read_text())
        for section, step_name in (
            ("config", "ml_options"),
            ("options", "optimization"),
        ):
            step = data[section]["step"][step_name]

            assert step["data"]["optimization_enabled"] == "Enable Smart Optimization"
            assert "LP optimizer" in step["data_description"]["optimization_enabled"]
            assert step["data"]["optimization_ev_integration"] == "PowerSync EV charger plans"
            assert "PowerSync-managed charger schedules" in step["data_description"][
                "optimization_ev_integration"
            ]
            assert "same charging demand" in step["data_description"][
                "optimization_ev_integration"
            ]
            assert (
                step["data"]["optimization_load_entity"]
                == "Historical load sensor"
            )
            assert "recorder-backed live household load sensor" in step[
                "data_description"
            ]["optimization_load_entity"]
            assert "no-EV load sensor" in step["data_description"][
                "optimization_load_entity"
            ]
            assert (
                step["data"]["optimization_planned_ev_load_entity"]
                == "Planned EV load forecast sensor"
            )
            assert "forecast-only EV demand" in step["data_description"][
                "optimization_planned_ev_load_entity"
            ]
            assert "always adds this sensor" in step["data_description"][
                "optimization_planned_ev_load_entity"
            ]
            assert step["data"]["monitoring_mode"] == "Monitoring mode"
            assert "Block battery and inverter control commands" in step["data_description"]["monitoring_mode"]
            assert step["data"]["hardware_backup_reserve"] == "Hardware backup reserve"
            assert "temporary hold or force-control modes" in step["data_description"]["hardware_backup_reserve"]
            assert "currently set in your battery manufacturer's app" in step["data_description"]["hardware_backup_reserve"]
            assert "does not change the battery's own setting" in step["data_description"]["hardware_backup_reserve"]
            assert step["data"]["optimization_max_grid_import_w"] == "Maximum grid import"
            assert "no grid import is allowed" in step["data_description"]["optimization_max_grid_import_w"]
            assert step["data"]["optimization_max_grid_export_w"] == "Maximum grid export"
            assert "DNSP export cap" in step["data_description"]["optimization_max_grid_export_w"]
            keys = list(step["data"])
            assert keys.index("optimization_backup_reserve") < keys.index("hardware_backup_reserve")
            assert keys.index("optimization_max_discharge_w") < keys.index("optimization_max_grid_export_w")
            assert keys.index("optimization_max_grid_export_w") < keys.index("optimization_max_grid_import_w")
            assert step["data"]["optimization_spread_export_enabled"] == "Spread export across window"
            assert "spreads planned battery export" in step["data_description"]["optimization_spread_export_enabled"]
            assert step["data"]["optimization_spread_import_enabled"] == "Spread import across window"
            assert "spreads planned grid charging" in step["data_description"]["optimization_spread_import_enabled"]
            assert step["data"]["profit_max_enabled"] == "Enable Profit Max"
            assert "profitable export opportunities" in step["data_description"]["profit_max_enabled"]
            assert step["data"]["charge_by_time_enabled"] == "Enable Charge By Time"
            assert "configured target SOC" in step["data_description"]["charge_by_time_enabled"]
            assert step["data"]["charge_by_time_target_time"] == "Charge By Time target time"
            assert step["data"]["charge_by_time_target_soc"] == "Charge By Time target SOC"
            assert keys.index("optimization_enabled") < keys.index("optimization_ev_integration")
            assert keys.index("optimization_ev_integration") < keys.index("optimization_planned_ev_load_entity")
            assert keys.index("optimization_planned_ev_load_entity") < keys.index("monitoring_mode")
            assert keys.index("profit_max_enabled") < keys.index("charge_by_time_enabled")
            assert keys.index("charge_by_time_enabled") < keys.index("charge_by_time_target_time")


def test_globird_tariff_guidance_is_translated():
    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        data = json.loads(path.read_text())
        config_step = data["config"]["step"]["aemo_config"]
        options_step = data["options"]["step"]["globird_options"]

        assert "{threshold_hint}" in config_step["description"]
        assert options_step["title"] == "GloBird / AEMO settings"
        assert "tariff source" in options_step["description"]


def test_ev_phase_load_management_options_and_translations_are_complete():
    source = CONFIG_FLOW_PATH.read_text()
    init_source = ast.get_source_segment(
        source,
        _options_flow_method("async_step_init"),
    )
    step_source = ast.get_source_segment(
        source,
        _options_flow_method("async_step_ev_load_management"),
    )

    assert '"ev_load_management"' in init_source
    for key in (
        "phase_type",
        "phase_load_management_enabled",
        "max_grid_import_amps",
        "phase_current_safety_margin_amps",
    ):
        assert f'"{key}"' in step_source, key
    # The three per-phase sensor keys are derived from the allocator's own
    # PHASES tuple so the form can never drift from the settings schema.
    assert 'f"phase_current_entity_{phase}" for phase in PHASES' in step_source

    # The step must reuse the single released allocator module, and its
    # non-raising validation contract, rather than a second implementation.
    assert "from .automations.ev_phase_allocator import" in step_source
    assert "validate_home_power_settings(settings)" in step_source
    assert "phase_load_safety_margin_amps" not in step_source
    assert "phase_load_sensor_max_age_seconds" not in step_source
    assert "await store.async_save()" in step_source
    assert "reset_phase_load_management_runtime(" in step_source

    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        data = json.loads(path.read_text())["options"]
        assert data["step"]["init"]["menu_options"]["ev_load_management"]
        step = data["step"]["ev_load_management"]
        assert set(step["data"]) == {
            "phase_type",
            "phase_load_management_enabled",
            "max_grid_import_amps",
            "phase_current_safety_margin_amps",
            "phase_current_entity_l1",
            "phase_current_entity_l2",
            "phase_current_entity_l3",
            "shared_circuit_enabled",
            "shared_circuit_limit_amps",
        }
        assert set(step["data_description"]) == set(step["data"])
        assert "certified breaker protection" in step["description"]
        assert "{validation_error}" in step["description"]
        assert data["error"]["invalid_phase_load_management"]
        assert data["error"]["storage_unavailable"]


def test_ev_load_management_step_clears_removed_phase_sensors():
    source = CONFIG_FLOW_PATH.read_text()
    step_source = ast.get_source_segment(
        source,
        _options_flow_method("async_step_ev_load_management"),
    )

    # An EntitySelector that the user empties is simply absent from user_input,
    # so a plain {**current, **user_input} merge could never clear a sensor.
    assert '{**{key: "" for key in phase_entity_keys}, **user_input}' in step_source
    assert "{**current, **submitted}" in step_source


def test_generic_confirmation_timeout_options_save_round_trip():
    """Keep a saved charger timeout when older clients omit the new form field."""
    key = "generic_charger_start_confirmation_timeout_seconds"
    method = _options_flow_method("_save_ev_options")
    assignment = next(node for node in method.body if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Name)
                and target.slice.id == "CONF_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT"
                for target in node.targets))
    module = ast.Module(body=[assignment], type_ignores=[])
    for submitted, saved, expected in [({key: 60}, 180, 60), ({}, 180, 180), ({}, None, 150)]:
        data = {"unrelated_option": "preserved"}
        namespace = {"ev_input": submitted, "final_data": data,
            "CONF_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT": key,
            "DEFAULT_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT": 150,
            "self": SimpleNamespace(_get_option=lambda name, default: saved if saved is not None else default)}
        exec(compile(module, str(CONFIG_FLOW_PATH), "exec"), namespace)
        assert data == {"unrelated_option": "preserved", key: expected}


def test_generic_confirmation_timeout_has_translated_form_help():
    key = "generic_charger_start_confirmation_timeout_seconds"
    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        payload = json.loads(path.read_text())
        for step_name in ("ev_charging",):
            form = _ev_charging_text(payload)
            assert key in form["data"]
            assert "150" in form["data_description"][key]
            assert "30–300" in form["data_description"][key]



def test_switch_only_price_level_priority_options_round_trip():
    key = "generic_charger_prioritise_price_level_ev"
    constant = "CONF_GENERIC_CHARGER_PRIORITISE_PRICE_LEVEL_EV"
    method = _options_flow_method("_save_ev_options")
    assignment = next(
        node for node in method.body if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Name)
            and target.slice.id == constant for target in node.targets
        )
    )
    code = compile(ast.Module(body=[assignment], type_ignores=[]), str(CONFIG_FLOW_PATH), "exec")
    for submitted, saved, expected in [({key: True}, {}, True),
                                        ({key: False}, {key: True}, False),
                                        ({}, {key: True}, True), ({}, {}, False)]:
        data = {}
        exec(code, {constant: key, "ev_input": submitted, "final_data": data,
                    "self": SimpleNamespace(_get_option=saved.get)})
        assert data[key] is expected
    for path in (STRINGS_PATH, TRANSLATIONS_PATH):
        fields = _ev_charging_text(json.loads(path.read_text()))
        assert key in fields["data"] and key in fields["data_description"]


def test_generic_confirmation_timeout_validation_rejects_unbounded_saved_input():
    import pytest

    validate = _run_top_level_function("_validate_generic_charger_confirmation_timeout")
    for value in (30, 150, 300, "60"):
        assert validate(value) == float(value)
    for value in (None, True, "invalid", 29, 301, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            validate(value)


@pytest.mark.parametrize(
    ("gateway_kw", "configured_kw", "detected"),
    [
        (None, 5.0, False),
        (5.0, 5.0, True),
        (5.0, None, True),
        (10.0, 5.0, False),  # a looser Powerwall limit does not cover the setting
    ],
)
def test_export_limit_confirmation_is_offered_only_without_a_powerwall_limit(
    gateway_kw, configured_kw, detected,
):
    method = _options_flow_method("_powerwall_export_limit_detected")
    namespace = {"DOMAIN": "power_sync", "Any": object}
    helper = next(
        node
        for node in ast.parse(
            (CONFIG_FLOW_PATH.parent / "tesla_export_limit.py").read_text()).body
        if getattr(node, "name", None) == "powerwall_limit_covers"
    )
    exec(compile(ast.Module(body=[helper], type_ignores=[]), "helper", "exec"), namespace)
    exec(compile(ast.Module(body=[method], type_ignores=[]), "flow", "exec"), namespace)
    coordinator = SimpleNamespace(
        _powerwall_gateway_export_limit_kw=lambda: gateway_kw)
    entry_data = {"optimization_coordinator": coordinator}
    flow = SimpleNamespace(
        hass=SimpleNamespace(data={"power_sync": {"e": entry_data}}),
        config_entry=SimpleNamespace(entry_id="e"),
    )

    check = namespace["_powerwall_export_limit_detected"]
    assert check(flow, configured_kw) is detected
    entry_data.clear()  # optimiser not running: nothing was detected
    assert check(flow, configured_kw) is False


def test_export_limit_confirmation_is_off_by_default_and_saved_only_when_shown():
    source = ast.get_source_segment(
        CONFIG_FLOW_PATH.read_text(), _options_flow_method("_async_step_optimization"))
    key = "CONF_OPTIMIZATION_EXPORT_LIMIT_ENFORCED"
    assert f"self._get_option({key}, False) is True" in source
    assert f"if {key} in submitted_fields:" in source
    fields = source.split("**export_limit_enforced_field", 1)
    assert fields[0].rindex("CONF_OPTIMIZATION_MAX_GRID_EXPORT_W") > fields[0].rindex(
        "CONF_OPTIMIZATION_MAX_DISCHARGE_W")
