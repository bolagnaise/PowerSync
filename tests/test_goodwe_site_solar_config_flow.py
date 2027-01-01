"""GoodWe whole-site solar sensor is configurable from the supported UI.

``custom_solar_power_entity`` must be offered when GoodWe is set up and when its
connection is edited, in both the direct-connection forms and the connection
profile forms, and the chosen sensor must survive a save followed by a reload
(re-opening the form shows it, the coordinator wiring reads it back).

The real config-flow step methods are extracted from ``config_flow.py`` and run
against stand-in Home Assistant objects, in the same style as the other
config-flow tests in this suite.
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import sys
import textwrap
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parent.parent
COMPONENT = ROOT / "custom_components" / "power_sync"
CONFIG_FLOW_PATH = COMPONENT / "config_flow.py"
STRINGS_PATH = COMPONENT / "strings.json"
TRANSLATIONS_PATH = COMPONENT / "translations" / "en.json"

SITE_SOLAR = "sensor.total_solar_power"
KEY = "custom_solar_power_entity"
_MISSING = object()


# --------------------------------------------------------------------------- #
# Stand-ins
# --------------------------------------------------------------------------- #

class _Marker:
    """Stand-in for ``vol.Optional`` / ``vol.Required`` schema keys."""

    def __init__(self, schema, default=_MISSING, description=None):
        self.schema = schema
        self.default = default
        self.description = description

    def __hash__(self):
        return hash((type(self).__name__, self.schema))

    def __eq__(self, other):
        return type(self) is type(other) and self.schema == other.schema


class _Optional(_Marker):
    pass


class _Required(_Marker):
    pass


_VOL = SimpleNamespace(Optional=_Optional, Required=_Required, Schema=lambda fields: dict(fields))


def _load_const_and_profiles():
    package = ModuleType("goodwe_flow_test")
    package.__path__ = [str(COMPONENT)]
    backend = ModuleType("goodwe_flow_test.battery_backend")
    backend.__path__ = [str(COMPONENT / "battery_backend")]
    sys.modules[package.__name__] = package
    sys.modules[backend.__name__] = backend
    modules = {}
    for name, path in (
        ("goodwe_flow_test.const", COMPONENT / "const.py"),
        ("goodwe_flow_test.battery_backend.profiles", COMPONENT / "battery_backend" / "profiles.py"),
    ):
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        modules[name] = module
    return modules["goodwe_flow_test.const"], modules["goodwe_flow_test.battery_backend.profiles"]


@pytest.fixture()
def flow():
    saved = {n: m for n, m in sys.modules.items() if n.startswith("goodwe_flow_test")}
    const, profiles = _load_const_and_profiles()
    try:
        yield _Flow(const, profiles)
    finally:
        for name in [n for n in sys.modules if n.startswith("goodwe_flow_test")]:
            sys.modules.pop(name, None)
        sys.modules.update(saved)


class _Flow:
    """Builds the real step methods inside a namespace of stand-ins."""

    def __init__(self, const, profiles) -> None:
        self.const = const
        self.profiles = profiles
        self.source = CONFIG_FLOW_PATH.read_text(encoding="utf-8")
        self.tree = ast.parse(self.source)
        self.namespace = self._namespace()

    # -- extraction --------------------------------------------------------- #
    def _segment(self, node) -> str:
        return textwrap.dedent(ast.get_source_segment(self.source, node, padded=True))

    def _function(self, name: str):
        for node in self.tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
                return node
        raise AssertionError(f"function {name} not found")

    def _method(self, class_name: str, name: str):
        for node in self.tree.body:
            if isinstance(node, ast.ClassDef) and node.name == class_name:
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name:
                        return item
        raise AssertionError(f"{class_name}.{name} not found")

    def _class_of(self, name: str) -> str:
        for node in self.tree.body:
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name:
                        return node.name
        raise AssertionError(f"{name} not found on any class")

    def _namespace(self) -> dict:
        ns = {k: v for k, v in vars(self.const).items() if not k.startswith("__")}
        ns.update(
            {
                "vol": _VOL,
                "Any": object,
                "FlowResult": dict,
                "_LOGGER": MagicMock(),
                "PROFILE_REGISTRY": self.profiles.PROFILE_REGISTRY,
                "profiles_for_system": self.profiles.profiles_for_system,
                "resolve_connection_profile": self.profiles.resolve_connection_profile,
                "BATTERY_SENSOR_DISPLAY_RECOMMENDED": "recommended",
                "BATTERY_SENSOR_DISPLAY_MODES": {"recommended": "Recommended"},
                # Unrelated GoodWe validation, covered by its own tests.
                "resolve_goodwe_ems_control_mode_for_protocol": lambda hass, mode, prefix, protocol: mode or "direct",
                "resolve_goodwe_ems_control_mode": lambda mode, prefix: mode or "direct",
                "resolve_goodwe_ems_entity_prefix": lambda hass, prefix: prefix,
                "validate_goodwe_ems_control_mode": lambda hass, mode, prefix: None,
                "goodwe_ems_control_options": lambda: [],
                "resolve_goodwe_port": lambda protocol, port: port or 8899,
            }
        )

        async def _telemetry_prefix(hass, prefix):
            return ""

        async def _connection_ok(hass, host, port):
            return {"success": True, "has_battery": True}

        ns["resolve_goodwe_entity_telemetry_prefix"] = _telemetry_prefix
        ns["test_goodwe_connection"] = _connection_ok
        # Selectors only need to be constructible.
        for name in (
            "EntitySelector", "EntitySelectorConfig", "TextSelector", "TextSelectorConfig",
            "TextSelectorType", "SelectSelector", "SelectSelectorConfig", "SelectSelectorMode",
            "SelectOptionDict", "BooleanSelector", "NumberSelector", "NumberSelectorConfig", "NumberSelectorMode",
        ):
            ns[name] = MagicMock(name=name)
        exec(self._segment(self._function("goodwe_site_solar_schema")), ns)  # noqa: S102
        return ns

    def bind(self, class_name: str, method_names: list[str], extras: dict) -> SimpleNamespace:
        """Return an object whose listed methods are the real, extracted ones."""
        ns = dict(self.namespace)
        ns.update(extras)
        owner = SimpleNamespace(**extras)
        for name in method_names:
            node = self._method(class_name, name)
            exec(self._segment(node), ns)  # noqa: S102
            setattr(owner, name, ns[name].__get__(owner))
        return owner


class _Entry:
    def __init__(self, data: dict, options: dict | None = None) -> None:
        self.data = dict(data)
        self.options = dict(options or {})
        self.entry_id = "entry1"


class _Hass:
    def __init__(self) -> None:
        self.reloads: list[str] = []
        self.data: dict = {}
        self.config_entries = SimpleNamespace(
            async_update_entry=self._update,
            async_reload=lambda entry_id: entry_id,
            async_entries=lambda domain: [],
            async_get_entry=lambda entry_id: None,
        )

    def _update(self, entry, *, data=None, options=None) -> None:
        if data is not None:
            entry.data = dict(data)
        if options is not None:
            entry.options = dict(options)

    def async_create_task(self, task) -> None:
        self.reloads.append(task)


def _options_flow(flow: _Flow, entry: _Entry, method_names: list[str], class_name: str | None = None):
    hass = _Hass()

    def _create_entry(**kw):
        # Home Assistant's options-flow manager stores the created entry's data
        # as the config entry's options.
        entry.options = dict(kw.get("data") or {})
        return {"type": "create_entry", **kw}

    # ``_get_option`` and the entry-saving helpers are the real implementations.
    all_methods = list(dict.fromkeys(method_names + ["_get_option", "_effective_battery_system", "_save_connection_and_reload", "_schedule_entry_reload"]))
    if class_name is None:
        class_name = flow._class_of(method_names[0])
    obj = flow.bind(
        class_name,
        all_methods,
        {
            "hass": hass,
            "config_entry": entry,
            "async_show_form": lambda **kw: {"type": "form", **kw},
            "async_create_entry": _create_entry,
            "async_abort": lambda **kw: {"type": "abort", **kw},
        },
    )

    async def _save_profile(data_updates):
        return obj._save_connection_and_reload(data_updates)

    obj._save_connection_profile_and_reload = _save_profile
    return obj


def _schema_key(result: dict, key: str):
    for marker in result["data_schema"]:
        if marker.schema == key:
            return marker
    return None


def _validate(schema: dict, user_input: dict) -> dict:
    """Mimic voluptuous: an omitted key that has a ``default`` is filled with it.

    Home Assistant validates submitted data against the form's schema *before*
    calling the step, so this is what the step actually receives.  A key with no
    ``default`` (including one that only carries a ``suggested_value``) stays
    omitted.
    """
    validated = dict(user_input)
    for marker in schema:
        if marker.schema not in validated and marker.default is not _MISSING:
            validated[marker.schema] = marker.default
    return validated


def _submit(obj, step: str, user_input: dict | None):
    """Open the form, validate the submission against its schema, then run the step."""
    if user_input is None:
        return asyncio.run(getattr(obj, step)(None))
    form = asyncio.run(getattr(obj, step)(None))
    assert form["type"] == "form"
    validated = _validate(form["data_schema"], user_input)
    return asyncio.run(getattr(obj, step)(validated))


def _suggested(form: dict, key: str):
    """The pre-filled value the frontend shows for ``key`` (None if none)."""
    marker = _schema_key(form, key)
    assert marker is not None
    assert marker.default is _MISSING, "a stored sensor must not be a validation default"
    return (marker.description or {}).get("suggested_value")


# --------------------------------------------------------------------------- #
# Direct connection: options flow
# --------------------------------------------------------------------------- #

_DIRECT_INPUT = {
    "goodwe_host": "192.0.2.10",
    "goodwe_protocol": "udp",
    "goodwe_port": 8899,
    "goodwe_ems_control_mode": "direct",
    "goodwe_ems_entity_prefix": "",
}


def test_entity_options_can_select_load_following_without_a_second_ip_connection(flow):
    entry = _Entry({"battery_system": "goodwe", "battery_connection_profile": "goodwe_ha"})
    obj = _options_flow(flow, entry, ["async_step_goodwe_connection_options"])
    form = _submit(obj, "async_step_goodwe_connection_options", None)
    assert isinstance(_schema_key(form, "goodwe_host"), _Optional)  # HA frontend must allow leaving it empty.
    saved = _submit(obj, "async_step_goodwe_connection_options", {
        **_DIRECT_INPUT, "goodwe_host": "", "goodwe_protocol": "tcp", "goodwe_port": 502,
        "goodwe_ems_control_mode": "entity", "goodwe_ems_entity_prefix": "goodwe",
        "goodwe_curtailment_method": "ems_load_following",
    })
    assert saved["type"] == "create_entry"
    assert entry.data["goodwe_curtailment_method"] == "ems_load_following"
    assert saved["data"]["goodwe_curtailment_method"] == "ems_load_following"
    assert entry.data["goodwe_host"] == ""


def test_negative_import_option_is_off_until_chosen(flow):
    entry = _Entry({"battery_system": "goodwe"})
    obj = _options_flow(flow, entry, ["async_step_goodwe_connection_options"])
    form = _submit(obj, "async_step_goodwe_connection_options", None)
    assert _schema_key(form, "goodwe_negative_import_enabled").default is False
    saved = _submit(obj, "async_step_goodwe_connection_options", _DIRECT_INPUT)
    assert saved["data"]["goodwe_negative_import_enabled"] is False
    saved = _submit(obj, "async_step_goodwe_connection_options", {
        **_DIRECT_INPUT, "goodwe_negative_import_enabled": True,
    })
    assert saved["data"]["goodwe_negative_import_enabled"] is True


def test_direct_options_still_require_an_ip_at_submission(flow):
    entry = _Entry({"battery_system": "goodwe"})
    obj = _options_flow(flow, entry, ["async_step_goodwe_connection_options"])
    result = _submit(obj, "async_step_goodwe_connection_options", {**_DIRECT_INPUT, "goodwe_host": ""})
    assert result["type"] == "form"
    assert result["errors"]["base"] == "goodwe_connect_failed"


def test_direct_options_form_offers_the_field_and_persists_it(flow):
    entry = _Entry({"battery_system": "goodwe"})
    obj = _options_flow(flow, entry, ["async_step_goodwe_connection_options"])

    form = _submit(obj, "async_step_goodwe_connection_options", None)
    assert _schema_key(form, KEY) is not None
    assert _suggested(form, KEY) is None  # nothing stored: nothing pre-filled

    saved = _submit(obj, "async_step_goodwe_connection_options", {**_DIRECT_INPUT, KEY: SITE_SOLAR})
    assert saved["type"] == "create_entry"
    assert entry.data[KEY] == SITE_SOLAR
    assert entry.options[KEY] == SITE_SOLAR
    assert saved["data"][KEY] == SITE_SOLAR
    assert obj.hass.reloads  # entry is reloaded so the coordinator picks it up

    # Re-open the form as Home Assistant would after the reload: value is retained.
    reopened = _submit(obj, "async_step_goodwe_connection_options", None)
    assert _suggested(reopened, KEY) == SITE_SOLAR


def test_direct_options_clearing_the_field_removes_it_everywhere(flow):
    entry = _Entry({"battery_system": "goodwe", KEY: SITE_SOLAR}, {KEY: SITE_SOLAR})
    obj = _options_flow(flow, entry, ["async_step_goodwe_connection_options"])

    _submit(obj, "async_step_goodwe_connection_options", dict(_DIRECT_INPUT))

    assert KEY not in entry.data
    assert KEY not in entry.options
    reopened = _submit(obj, "async_step_goodwe_connection_options", None)
    assert _suggested(reopened, KEY) is None


# --------------------------------------------------------------------------- #
# Initial setup: profile setup -> GoodWe connection -> the real _create_final_entry
#
# The connection-profile setup form is the single, authoritative setup form for
# the whole-site sensor.  The direct GoodWe connection form that may follow must
# not repeat it: two selections would compete when _create_final_entry() merges
# the collected data, and the earlier one used to win (even over a cleared field).
# --------------------------------------------------------------------------- #

_SETUP_METHODS = [
    "async_step_battery_connection_profile_setup",
    "async_step_goodwe_connection",
    "_route_to_battery_setup",
    "_create_final_entry",
]

_PROFILE_SETUP_INPUT = {
    "battery_connection_profile": "goodwe_direct",
    "battery_sensor_display_mode": "recommended",
}

SITE_SOLAR_B = "sensor.other_site_solar_power"


def _setup_flow(flow: _Flow):
    created: dict = {}

    def _create_entry(**kw):
        created["entry"] = kw
        return {"type": "create_entry", **kw}

    extras = {
        "hass": _Hass(),
        "_selected_battery_system": "goodwe",
        "_selected_electricity_provider": "amber",
        "_optimization_provider": "native",
        "_aemo_only_mode": False,
        "_custom_tariff_data": {},
        "_ml_options": {},
        "_battery_profile_data": {},
        "_goodwe_data": {},
        "async_show_form": lambda **kw: {"type": "form", **kw},
        "async_create_entry": _create_entry,
    }
    for name in (
        "_amber_data", "_teslemetry_data", "_site_data", "_aemo_data", "_agl_data",
        "_globird_data", "_covau_data", "_flow_power_data", "_octopus_data",
        "_localvolts_data", "_tesla_electric_data", "_epex_data",
    ):
        extras[name] = {}
    obj = flow.bind(flow._class_of(_SETUP_METHODS[0]), _SETUP_METHODS, extras)
    return obj, created


def test_switch_to_solplanet_opens_connection_profile(flow):
    async def profile():
        return {"type": "form", "step_id": "battery_connection_profile"}

    obj = flow.bind(
        "PowerSyncOptionsFlow",
        ["_route_to_battery_options"],
        {"async_step_battery_connection_profile": profile},
    )
    result = asyncio.run(obj._route_to_battery_options("solplanet"))
    assert result["step_id"] == "battery_connection_profile"


def test_legacy_solplanet_to_monitoring_performs_handoff_before_saving(flow):
    entry = _Entry({
        "battery_system": "solplanet",
        "battery_connection_profile": "solplanet_ha",
        "solplanet_battery_capacity_kwh": 13.5,
        "solplanet_inverter_ac_limit_kw": 5,
    })
    events = []
    obj = flow.bind(
        "PowerSyncOptionsFlow",
        ["_save_connection_profile_and_reload"],
        {
            "hass": _Hass(), "config_entry": entry,
            "_effective_battery_system": lambda: "solplanet",
            "_get_option": lambda key: entry.options.get(key, entry.data.get(key)),
            "_save_connection_and_reload": lambda updates: events.append(("save", updates)),
            "async_abort": lambda **kwargs: kwargs,
        },
    )
    env = obj._save_connection_profile_and_reload.__func__.__globals__

    async def handoff(*_args):
        events.append(("handoff",))

    env["async_prepare_monitoring_handoff"] = handoff
    env["finish_monitoring_handoff"] = lambda *_args: events.append(("finish",))
    asyncio.run(obj._save_connection_profile_and_reload({
        "battery_connection_profile": "solplanet_ha",
        "solplanet_profile_explicit": True,
    }))
    assert [event[0] for event in events] == ["handoff", "save", "finish"]


def test_solplanet_control_selection_waits_for_control_configuration(flow):
    entry = _Entry({"battery_system": "solplanet", "battery_connection_profile": "solplanet_ha"})
    obj = _options_flow(flow, entry, ["async_step_battery_connection_profile"])
    source = SimpleNamespace(entry_id="solplanet-entry", domain="solplanet", title="Solplanet")
    obj.hass.config_entries.async_entries = lambda domain: [source] if domain == "solplanet" else []
    obj.hass.config_entries.async_get_entry = lambda entry_id: source
    env = obj.async_step_battery_connection_profile.__func__.__globals__
    env["discover_battery_sensor_catalog"] = lambda *args, **kwargs: {}
    env["discover_canonical_entities"] = lambda *args, **kwargs: ({}, [])

    async def control_form():
        return {"type": "form", "step_id": "solplanet_connection"}

    obj.async_step_solplanet_connection = control_form
    result = asyncio.run(obj.async_step_battery_connection_profile({
        "battery_connection_profile": "solplanet_control",
        "battery_sensor_display_mode": "recommended",
    }))
    assert result["step_id"] == "solplanet_connection"
    assert entry.data["battery_connection_profile"] == "solplanet_ha"
    assert obj._pending_solplanet_profile_updates["solplanet_profile_explicit"] is True
    assert obj._pending_solplanet_profile_updates["battery_integration_config_entry_id"] == source.entry_id


def test_solplanet_monitoring_selection_persists_explicit_choice(flow):
    entry = _Entry({
        "battery_system": "solplanet",
        "battery_connection_profile": "solplanet_ha",
        "solplanet_battery_capacity_kwh": 13.5,
        "solplanet_inverter_ac_limit_kw": 5,
    })
    obj = _options_flow(flow, entry, ["async_step_battery_connection_profile"])
    source = SimpleNamespace(entry_id="solplanet-entry", domain="solplanet", title="Solplanet")
    obj.hass.config_entries.async_entries = lambda domain: [source] if domain == "solplanet" else []
    obj.hass.config_entries.async_get_entry = lambda entry_id: source
    env = obj.async_step_battery_connection_profile.__func__.__globals__
    env["discover_battery_sensor_catalog"] = lambda *args, **kwargs: {}
    env["discover_canonical_entities"] = lambda *args, **kwargs: ({}, [])
    result = asyncio.run(obj.async_step_battery_connection_profile({
        "battery_connection_profile": "solplanet_ha",
        "battery_sensor_display_mode": "recommended",
    }))
    assert result["type"] == "create_entry"
    assert entry.options["solplanet_profile_explicit"] is True
    assert entry.options["monitoring_mode"] is True
    assert flow.profiles.resolve_connection_profile(entry.data, entry.options).monitoring_only


def test_solplanet_setup_saves_source_and_monitoring_profile(flow):
    obj, _ = _setup_flow(flow)
    obj._selected_battery_system = "solplanet"
    obj._ml_options = {
        "optimization_battery_capacity_wh": 13500,
        "optimization_max_charge_w": 3200,
        "optimization_max_discharge_w": 4500,
    }
    source = SimpleNamespace(entry_id="solplanet-entry", domain="solplanet", title="Solplanet")
    obj.hass.config_entries.async_entries = lambda domain: [source] if domain == "solplanet" else []
    obj.hass.config_entries.async_get_entry = lambda entry_id: source if entry_id == source.entry_id else None
    env = obj.async_step_battery_connection_profile_setup.__func__.__globals__
    env["discover_battery_sensor_catalog"] = lambda *args, **kwargs: {}
    env["discover_canonical_entities"] = lambda *args, **kwargs: ({}, [])
    result = asyncio.run(obj.async_step_battery_connection_profile_setup({
        "battery_connection_profile": "solplanet_ha",
        "battery_sensor_display_mode": "recommended",
    }))
    assert result["type"] == "create_entry"
    assert result["title"] == "PowerSync - Solplanet"
    assert result["data"]["battery_integration_config_entry_id"] == source.entry_id
    assert result["data"]["battery_connection_profile"] == "solplanet_ha"
    assert result["data"]["monitoring_mode"] is True
    assert result["data"]["optimization_battery_capacity_wh"] == 13500
    assert result["data"]["optimization_max_charge_w"] == 3200
    assert result["data"]["optimization_max_discharge_w"] == 4500


def test_solplanet_setup_rejects_missing_required_telemetry(flow):
    obj, _ = _setup_flow(flow)
    obj._selected_battery_system = "solplanet"
    source = SimpleNamespace(entry_id="solplanet-entry", domain="solplanet", title="Solplanet")
    obj.hass.config_entries.async_entries = lambda domain: [source] if domain == "solplanet" else []
    obj.hass.config_entries.async_get_entry = lambda entry_id: source
    env = obj.async_step_battery_connection_profile_setup.__func__.__globals__
    env["discover_battery_sensor_catalog"] = lambda *args, **kwargs: {}
    env["discover_canonical_entities"] = lambda *args, **kwargs: ({}, ["grid_power"])
    result = asyncio.run(obj.async_step_battery_connection_profile_setup({
        "battery_connection_profile": "solplanet_ha",
        "battery_sensor_display_mode": "recommended",
    }))
    assert result["type"] == "form"
    assert result["errors"]["base"] == "battery_integration_missing_telemetry"


def _run_setup(obj, profile_inputs: list[dict], goodwe_input: dict | None = None):
    """Drive profile setup (re-submitted once per item, as when a user goes back),
    then the GoodWe connection form it routes to.  Every submission is validated
    against the schema of the form it was made on, as Home Assistant does.

    Returns (profile form, goodwe connection form, final result).
    """
    profile_form = asyncio.run(obj.async_step_battery_connection_profile_setup(None))
    result = None
    for user_input in profile_inputs:
        form = asyncio.run(obj.async_step_battery_connection_profile_setup(None))
        validated = _validate(form["data_schema"], user_input)
        result = asyncio.run(obj.async_step_battery_connection_profile_setup(validated))
    assert result["type"] == "form" and result["step_id"] == "goodwe_connection"
    connection_form = result
    validated = _validate(connection_form["data_schema"], goodwe_input or dict(_DIRECT_INPUT))
    final = asyncio.run(obj.async_step_goodwe_connection(validated))
    return profile_form, connection_form, final


def test_setup_profile_form_is_the_only_setup_form_for_the_sensor(flow):
    obj, _created = _setup_flow(flow)

    profile_form, connection_form, _final = _run_setup(
        obj, [{**_PROFILE_SETUP_INPUT, KEY: SITE_SOLAR}]
    )

    assert _schema_key(profile_form, KEY) is not None
    assert _schema_key(connection_form, KEY) is None


def test_setup_sensor_chosen_on_the_profile_form_reaches_the_entry(flow):
    obj, created = _setup_flow(flow)

    _run_setup(obj, [{**_PROFILE_SETUP_INPUT, KEY: SITE_SOLAR}])

    assert created["entry"]["data"][KEY] == SITE_SOLAR
    assert created["entry"]["data"]["goodwe_host"] == "192.0.2.10"


def test_setup_without_a_site_sensor_saves_none(flow):
    obj, created = _setup_flow(flow)

    _run_setup(obj, [dict(_PROFILE_SETUP_INPUT)])

    assert KEY not in created["entry"]["data"]


def test_setup_going_back_and_changing_the_sensor_keeps_the_last_choice(flow):
    obj, created = _setup_flow(flow)

    _run_setup(
        obj,
        [
            {**_PROFILE_SETUP_INPUT, KEY: SITE_SOLAR},
            {**_PROFILE_SETUP_INPUT, KEY: SITE_SOLAR_B},
        ],
    )

    assert created["entry"]["data"][KEY] == SITE_SOLAR_B


def test_setup_going_back_and_clearing_the_sensor_removes_it(flow):
    obj, created = _setup_flow(flow)

    _run_setup(
        obj,
        [
            {**_PROFILE_SETUP_INPUT, KEY: SITE_SOLAR},
            dict(_PROFILE_SETUP_INPUT),
        ],
    )

    assert KEY not in created["entry"]["data"]


def test_setup_connection_form_cannot_override_the_profile_choice(flow):
    # Even a stale value submitted to the connection form must not displace (or
    # resurrect) the sensor chosen on the profile form.
    obj, created = _setup_flow(flow)

    _run_setup(
        obj,
        [{**_PROFILE_SETUP_INPUT, KEY: SITE_SOLAR}],
        goodwe_input={**_DIRECT_INPUT, KEY: SITE_SOLAR_B},
    )
    assert created["entry"]["data"][KEY] == SITE_SOLAR

    obj, created = _setup_flow(flow)
    _run_setup(
        obj,
        [dict(_PROFILE_SETUP_INPUT)],
        goodwe_input={**_DIRECT_INPUT, KEY: SITE_SOLAR_B},
    )
    assert KEY not in created["entry"]["data"]


# --------------------------------------------------------------------------- #
# Connection-profile options form (also the only route for Home Assistant
# GoodWe entries, which have no inverter IP)
# --------------------------------------------------------------------------- #

def _profile_entry(**extra) -> _Entry:
    data = {
        "battery_system": "goodwe",
        "battery_connection_profile": "goodwe_direct",
        "goodwe_ems_control_mode": "direct",
        **extra,
    }
    return _Entry(data)


_PROFILE_INPUT = {
    "battery_connection_profile": "goodwe_direct",
    "battery_sensor_display_mode": "recommended",
}


def test_profile_options_form_offers_the_field_and_persists_it(flow):
    entry = _profile_entry()
    obj = _options_flow(flow, entry, ["async_step_battery_connection_profile"])

    form = _submit(obj, "async_step_battery_connection_profile", None)
    assert _schema_key(form, KEY) is not None
    assert _suggested(form, KEY) is None

    saved = _submit(obj, "async_step_battery_connection_profile", {**_PROFILE_INPUT, KEY: SITE_SOLAR})
    assert saved["type"] == "create_entry"
    assert entry.data[KEY] == SITE_SOLAR
    assert entry.options[KEY] == SITE_SOLAR

    reopened = _submit(obj, "async_step_battery_connection_profile", None)
    assert _suggested(reopened, KEY) == SITE_SOLAR


def test_profile_options_clearing_the_field_is_saved_as_empty(flow):
    entry = _profile_entry(**{KEY: SITE_SOLAR})
    obj = _options_flow(flow, entry, ["async_step_battery_connection_profile"])

    _submit(obj, "async_step_battery_connection_profile", dict(_PROFILE_INPUT))

    assert entry.options[KEY] == ""
    reopened = _submit(obj, "async_step_battery_connection_profile", None)
    assert _suggested(reopened, KEY) is None


def test_non_goodwe_profile_form_does_not_offer_the_field(flow):
    entry = _Entry(
        {"battery_system": "foxess", "battery_connection_profile": "foxess_modbus"}
    )
    obj = _options_flow(flow, entry, ["async_step_battery_connection_profile"])

    form = _submit(obj, "async_step_battery_connection_profile", None)

    assert _schema_key(form, KEY) is None


# --------------------------------------------------------------------------- #
# Profile setup form wiring and strings
# --------------------------------------------------------------------------- #

def test_goodwe_connection_keys_include_the_site_sensor_so_switching_clears_it():
    source = CONFIG_FLOW_PATH.read_text(encoding="utf-8")
    block = source.split("BATTERY_SYSTEM_GOODWE: (", 1)[1].split("),", 1)[0]

    assert "CONF_CUSTOM_SOLAR_POWER_ENTITY" in block


@pytest.mark.parametrize("path", [STRINGS_PATH, TRANSLATIONS_PATH])
def test_every_goodwe_form_labels_the_field_as_whole_site_pv(path):
    strings = json.loads(path.read_text(encoding="utf-8"))
    steps = []
    for section in ("config", "options"):
        for step_id in (
            "goodwe_connection",
            "goodwe_connection_options",
            "battery_connection_profile",
            "battery_connection_profile_setup",
        ):
            step = strings.get(section, {}).get("step", {}).get(step_id)
            if step and "data" in step:
                steps.append((section, step_id, step))

    assert steps, "no GoodWe form strings found"
    # Initial setup (config flow) carries the label on the profile setup form...
    assert ("config", "battery_connection_profile_setup") in {(sec, sid) for sec, sid, _ in steps}
    # ...which is the only setup form for the sensor, so the setup copy of the
    # direct connection form must not label a field it no longer has.
    setup_connection = strings["config"]["step"]["goodwe_connection"]
    assert KEY not in setup_connection["data"]
    assert KEY not in setup_connection["data_description"]
    steps = [(sec, sid, st) for sec, sid, st in steps if KEY in st["data"]]
    assert {(sec, sid) for sec, sid, _ in steps} == {
        ("config", "battery_connection_profile_setup"),
        ("options", "goodwe_connection_options"),
        ("options", "battery_connection_profile"),
        ("options", "battery_connection_profile_setup"),
    }
    for section, step_id, step in steps:
        label = step["data"].get(KEY, "")
        assert "whole-site" in label.lower() and "all pv" in label.lower(), (section, step_id)
        assert "AC-coupled" in step["data_description"][KEY], (section, step_id)
