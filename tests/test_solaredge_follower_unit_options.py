"""SolarEdge leader/follower unit IDs are validated and stored by both forms."""

import ast
import asyncio
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "custom_components/power_sync/config_flow.py"


class _Stub:
    """Absorb schema construction; the tests inspect saved data and errors."""

    def __init__(self, name="stub"):
        self._name = name

    def __call__(self, *args, **kwargs):
        return _Stub()

    def __getattr__(self, name):
        return _Stub(name)


def _flow_method(monkeypatch, cls_name, method_name):
    package = ModuleType("follower_options")
    package.__path__ = [str(ROOT / "custom_components/power_sync")]
    inverters = ModuleType("follower_options.inverters")
    inverters.__path__ = [str(ROOT / "custom_components/power_sync/inverters")]
    monkeypatch.setitem(sys.modules, "follower_options", package)
    monkeypatch.setitem(sys.modules, "follower_options.inverters", inverters)
    tree = ast.parse(SOURCE.read_text())
    cls = next(n for n in tree.body if getattr(n, "name", None) == cls_name)
    method = next(n for n in cls.body if getattr(n, "name", None) == method_name)
    namespace = {n.id: n.id for n in ast.walk(method) if isinstance(n, ast.Name) and n.id.isupper()}
    namespace.update(
        __package__="follower_options", Any=object, FlowResult=dict,
        vol=_Stub(), TextSelector=_Stub(), TextSelectorConfig=_Stub(), TextSelectorType=_Stub(),
        NumberSelector=_Stub(), NumberSelectorConfig=_Stub(), NumberSelectorMode=_Stub(),
        BooleanSelector=_Stub(), SelectSelector=_Stub(), SelectSelectorConfig=_Stub(),
        SelectSelectorMode=_Stub(), SelectOptionDict=_Stub(), EntitySelector=_Stub(),
        EntitySelectorConfig=_Stub(), INVERTER_BRANDS={},
        get_models_for_brand=lambda *args: {"se": "SolarEdge"},
        get_brand_defaults=lambda *args: {"port": 502, "slave_id": 1},
        DEFAULT_INVERTER_SLAVE_ID=1, DEFAULT_SOLAREDGE_PORT=502,
        DEFAULT_SOLAREDGE_SLAVE_ID=1, DEFAULT_SOLAREDGE_RATED_POWER_W=5000,
        DEFAULT_INVERTER_PORT=502, DEFAULT_INVERTER_RESTORE_SOC=90,
    )
    exec(compile(ast.fix_missing_locations(ast.Module(body=[method], type_ignores=[])), str(SOURCE), "exec"), namespace)
    return namespace[method_name]


def _ac_flow(saved, shown):
    return SimpleNamespace(
        _inverter_brand="solaredge", _from_menu=True,
        config_entry=SimpleNamespace(data={}),
        _save_and_finish=lambda data: saved.update(data) or data,
        _get_option=lambda key, default=None: default,
        async_show_form=lambda **kwargs: shown.update(kwargs) or kwargs,
        hass=None,
    )


@pytest.mark.parametrize("raw, expected", [(" 3,2 ,3", "3, 2"), ("", ""), (None, "")])
def test_ac_inverter_options_store_canonical_follower_unit_ids(monkeypatch, raw, expected):
    step = _flow_method(monkeypatch, "PowerSyncOptionsFlow", "async_step_inverter_config")
    saved, shown = {}, {}
    user_input = {"CONF_INVERTER_HOST": "10.0.0.5", "CONF_INVERTER_SLAVE_ID": 1,
                  "CONF_INVERTER_RATED_POWER_W": 15000}
    if raw is not None:
        user_input["CONF_INVERTER_FOLLOWER_UNIT_IDS"] = raw
    asyncio.run(step(_ac_flow(saved, shown), user_input))
    assert not shown
    assert saved["CONF_INVERTER_FOLLOWER_UNIT_IDS"] == expected
    assert saved["CONF_INVERTER_RATED_POWER_W"] == 15000


@pytest.mark.parametrize("raw", ["1", "2, x", "0", "300"])
def test_ac_inverter_options_reject_malformed_follower_unit_ids(monkeypatch, raw):
    step = _flow_method(monkeypatch, "PowerSyncOptionsFlow", "async_step_inverter_config")
    saved, shown = {}, {}
    asyncio.run(step(_ac_flow(saved, shown), {
        "CONF_INVERTER_HOST": "10.0.0.5", "CONF_INVERTER_SLAVE_ID": 1,
        "CONF_INVERTER_RATED_POWER_W": 15000, "CONF_INVERTER_FOLLOWER_UNIT_IDS": raw,
    }))
    assert saved == {}
    assert shown["errors"] == {"CONF_INVERTER_FOLLOWER_UNIT_IDS": "solaredge_follower_unit_ids_invalid"}


def _connection_flow(monkeypatch, created, shown, constructed):
    import importlib

    class Controller:
        def __init__(self, **kwargs):
            constructed.append(kwargs)

        async def connect(self):
            return True

        async def disconnect(self):
            return None

    solaredge = importlib.import_module("follower_options.inverters.solaredge")
    monkeypatch.setattr(solaredge, "SolarEdgeController", Controller)
    entry = SimpleNamespace(data={"keep": True}, options={})
    hass = SimpleNamespace(config_entries=SimpleNamespace(
        async_update_entry=lambda entry_, data: entry_.__dict__.update(data=data)))
    return SimpleNamespace(
        config_entry=entry, hass=hass,
        _get_option=lambda key, default=None: default,
        _schedule_entry_reload=lambda: None,
        async_create_entry=lambda title, data: created.update(data) or data,
        async_show_form=lambda **kwargs: shown.update(kwargs) or kwargs,
    )


def _connection_input(raw):
    return {"CONF_SOLAREDGE_HOST": "10.0.0.5", "CONF_SOLAREDGE_PORT": 502,
            "CONF_SOLAREDGE_SLAVE_ID": 1, "CONF_SOLAREDGE_RATED_POWER_W": 15000,
            "CONF_SOLAREDGE_FOLLOWER_UNIT_IDS": raw}


def test_solaredge_connection_options_store_and_construct_with_followers(monkeypatch):
    step = _flow_method(monkeypatch, "PowerSyncOptionsFlow", "async_step_solaredge_connection")
    created, shown, constructed = {}, {}, []
    flow = _connection_flow(monkeypatch, created, shown, constructed)
    asyncio.run(step(flow, _connection_input("2 3")))
    assert not shown
    assert created["CONF_SOLAREDGE_FOLLOWER_UNIT_IDS"] == "2, 3"
    assert flow.config_entry.data["CONF_SOLAREDGE_FOLLOWER_UNIT_IDS"] == "2, 3"
    assert constructed[0]["follower_unit_ids"] == "2, 3"


@pytest.mark.parametrize("raw", ["1", "abc"])
def test_solaredge_connection_options_reject_followers_before_connecting(monkeypatch, raw):
    step = _flow_method(monkeypatch, "PowerSyncOptionsFlow", "async_step_solaredge_connection")
    created, shown, constructed = {}, {}, []
    asyncio.run(step(_connection_flow(monkeypatch, created, shown, constructed), _connection_input(raw)))
    assert created == {} and constructed == []
    assert shown["errors"] == {"CONF_SOLAREDGE_FOLLOWER_UNIT_IDS": "solaredge_follower_unit_ids_invalid"}


def test_solaredge_setup_step_keeps_followers_in_new_entry(monkeypatch):
    step = _flow_method(monkeypatch, "PowerSyncConfigFlow", "async_step_solaredge")
    created, shown, constructed = {}, {}, []
    flow = _connection_flow(monkeypatch, created, shown, constructed)
    flow._solaredge_data = {}
    flow._create_final_entry = lambda: created.update(flow._solaredge_data) or created
    asyncio.run(step(flow, _connection_input("2")))
    assert created["CONF_SOLAREDGE_FOLLOWER_UNIT_IDS"] == "2"
    assert constructed[0]["follower_unit_ids"] == "2"


def test_every_follower_field_and_error_has_english_text():
    import json
    for name in ("strings.json", "translations/en.json"):
        data = json.loads((ROOT / "custom_components/power_sync" / name).read_text())
        assert data["options"]["step"]["inverter_config"]["data"]["inverter_follower_unit_ids"]
        assert data["options"]["step"]["inverter_config"]["data_description"]["inverter_follower_unit_ids"]
        for top, step in (("config", "solaredge"), ("options", "solaredge_connection")):
            assert data[top]["step"][step]["data"]["solaredge_follower_unit_ids"]
            assert data[top]["step"][step]["data_description"]["solaredge_follower_unit_ids"]
        for top in ("config", "options"):
            assert data[top]["error"]["solaredge_follower_unit_ids_invalid"]


def test_battery_path_curtailment_controller_is_rebuilt_with_followers(monkeypatch):
    import importlib

    init_source = ROOT / "custom_components/power_sync/__init__.py"
    tree = ast.parse(init_source.read_text())
    getter = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_get_solaredge_curtailment_controller"
    )
    package = ModuleType("follower_runtime")
    package.__path__ = [str(ROOT / "custom_components/power_sync")]
    inverters = ModuleType("follower_runtime.inverters")
    inverters.__path__ = [str(ROOT / "custom_components/power_sync/inverters")]
    monkeypatch.setitem(sys.modules, "follower_runtime", package)
    monkeypatch.setitem(sys.modules, "follower_runtime.inverters", inverters)
    solaredge = importlib.import_module("follower_runtime.inverters.solaredge")
    options = {"CONF_SOLAREDGE_HOST": "10.0.0.5", "CONF_SOLAREDGE_FOLLOWER_UNIT_IDS": "2"}
    namespace = {n.id: n.id for n in ast.walk(getter) if isinstance(n, ast.Name) and n.id.isupper()}
    namespace.update(
        __package__="follower_runtime",
        battery_connection_profile=SimpleNamespace(profile_id="solaredge_composite"),
        entry=SimpleNamespace(options=options, data={}),
        hass=None, DEFAULT_SOLAREDGE_PORT=502, DEFAULT_SOLAREDGE_SLAVE_ID=1,
        DEFAULT_SOLAREDGE_RATED_POWER_W=15000,
    )
    getter.decorator_list = []
    exec(compile(ast.fix_missing_locations(ast.Module(body=[getter], type_ignores=[])), str(init_source), "exec"), namespace)
    get = namespace["_get_solaredge_curtailment_controller"]

    entry_data = {}
    first = get(entry_data)
    assert isinstance(first, solaredge.SolarEdgeController)
    assert first.unit_ids == (1, 2)
    assert get(entry_data) is first
    options["CONF_SOLAREDGE_FOLLOWER_UNIT_IDS"] = "2, 3"
    second = get(entry_data)
    assert second is not first and second.unit_ids == (1, 2, 3)


def test_follower_fields_use_suggested_values_so_they_can_be_cleared():
    """A ``default=`` refills an omitted field, so followers could never be removed."""
    tree = ast.parse(SOURCE.read_text())
    fields = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "Optional"
        and node.args and getattr(node.args[0], "id", "").endswith("_FOLLOWER_UNIT_IDS")
    ]
    assert len(fields) == 3
    for node in fields:
        keywords = {keyword.arg for keyword in node.keywords}
        assert "default" not in keywords and "description" in keywords
