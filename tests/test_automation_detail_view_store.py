"""Ticket 222: mobile-app automation edits must use the real AutomationStore API.

The detail view called ``store.get(...)``, which ``AutomationStore`` does not
define, so every PUT (save an edited automation) and single GET returned 500.
Exercise the real view methods against the real store methods.
"""
import ast
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import load_power_sync_function, load_power_sync_submodule, load_source_node

ROOT = Path(__file__).resolve().parents[1] / "custom_components/power_sync"
PACKAGE = "automation_detail_view_test"


class _Response:
    def __init__(self, body, status=200):
        self.body, self.status = body, status


class _Request:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return json.loads(json.dumps(self._body))


def _store():
    node = load_source_node(ROOT / "automations/__init__.py", "AutomationStore")
    ns = {"Dict": dict, "Any": object, "Optional": object, "List": list,
          "HomeAssistant": object, "_LOGGER": logging.getLogger(PACKAGE),
          "datetime": __import__("datetime").datetime}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), "<store>", "exec",
                 flags=__import__("__future__").annotations.compiler_flag), ns)
    store = object.__new__(ns["AutomationStore"])
    store._data = {"automations": [], "next_id": 1, "push_tokens": {}}
    store._runtime_dirty = False

    async def async_save():
        store.saved = True
    store.async_save = async_save
    return store


def _view(store):
    load_power_sync_submodule("powerwall_local.automation_controls", PACKAGE)
    ns = {"__package__": PACKAGE, "__name__": f"{PACKAGE}.probe"}
    load_power_sync_function("_automation_battery_action_validation_error", ns)
    load_power_sync_function("_automation_trigger_validation_error", ns)
    node = load_source_node(ROOT / "__init__.py", "AutomationDetailView")
    node.bases = []
    ns.update(DOMAIN="power_sync", _LOGGER=logging.getLogger(PACKAGE),
              web=SimpleNamespace(Request=object, Response=object, json_response=_Response),
              HomeAssistant=object)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), "<view>", "exec",
                 flags=__import__("__future__").annotations.compiler_flag), ns)
    view = object.__new__(ns["AutomationDetailView"])
    view._hass = SimpleNamespace(data={"power_sync": {"automation_store": store}})
    return view


def _automation(store):
    return store.create({"name": "Cheap charge", "trigger": {"time_window_start": "01:00"},
                         "actions": [{"action_type": "send_notification", "parameters": {"message": "hi"}}]})


@pytest.mark.asyncio
async def test_saving_an_edited_automation_updates_it_instead_of_500():
    store = _store()
    created = _automation(store)
    view = _view(store)
    response = await view.put(_Request({"name": "Renamed", "battery_action_contract_version": 3}), str(created["id"]))
    assert response.status == 200, response.body
    assert response.body["automation"]["name"] == "Renamed"
    assert store.get_by_id(created["id"])["name"] == "Renamed"
    assert getattr(store, "saved", False)


@pytest.mark.asyncio
async def test_single_automation_get_and_missing_id():
    store = _store()
    created = _automation(store)
    view = _view(store)
    response = await view.get(None, str(created["id"]))
    assert response.status == 200, response.body
    assert response.body["automation"]["id"] == created["id"]
    assert (await view.get(None, "999")).status == 404
    assert (await view.put(_Request({"name": "x"}), "999")).status == 404


@pytest.mark.asyncio
async def test_older_client_still_cannot_overwrite_a_versioned_battery_action():
    store = _store()
    created = store.create({"name": "Up to", "trigger": {}, "actions": [{
        "action_type": "battery_output",
        "parameters": {"schema_version": 1, "power_w": 1800, "duration_seconds": 60, "output_mode": "up_to"}}]})
    view = _view(store)
    response = await view.put(_Request({"actions": [{"action_type": "send_notification", "parameters": {}}],
                                        "battery_action_contract_version": 2}), str(created["id"]))
    assert response.status == 409, response.body
    assert store.get_by_id(created["id"])["actions"][0]["action_type"] == "battery_output"
