"""Runtime regression coverage for manual Tesla readiness resolution."""

from __future__ import annotations

import ast
import asyncio
import sys
from pathlib import Path
from types import MethodType, SimpleNamespace


INIT_PATH = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "power_sync"
    / "__init__.py"
)
VIN = "5YJTEST0000000001"


def _manual_plugged_in_method():
    tree = ast.parse(INIT_PATH.read_text())
    command_view = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "EVVehicleCommandView"
    )
    methods = [
        node for node in command_view.body
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
        and node.name in (
            "_is_vehicle_plugged_in", "_normalized_status_says_plugged_in",
        )
    ]
    assert len(methods) == 2
    namespace = {
        "DOMAIN": "power_sync",
        "CONF_EV_PROVIDER": "ev_provider",
        "EV_PROVIDER_HA_TESLA_BLE": "ha_tesla_ble",
        "dt_util": SimpleNamespace(utcnow=lambda: None),
        "get_tesla_ble_plug_state": lambda *_args: None,
        "_ble_prefix_for_vehicle": lambda *_args: None,
        "_vehicle_matches_identifier": (
            lambda vehicle, identifier: vehicle.get("vehicle_id") == identifier
        ),
        "_LOGGER": SimpleNamespace(debug=lambda *_args: None, warning=lambda *_args: None),
    }
    exec(
        compile(ast.Module(body=methods, type_ignores=[]), str(INIT_PATH), "exec"),
        namespace,
    )
    return namespace["_is_vehicle_plugged_in"], namespace


def _view(status):
    method, namespace = _manual_plugged_in_method()
    namespace["_get_ev_vehicles_status"] = lambda _hass, _entry: status
    hass = SimpleNamespace(data={"power_sync": {"_ev_cache": {}}})

    async def no_entity(*_args):
        return None

    view = SimpleNamespace(
        _hass=hass,
        _get_tesla_ev_entity=no_entity,
        _get_powersync_config=lambda: {},
        _get_powersync_entry=lambda: object(),
    )
    view._normalized_status_says_plugged_in = MethodType(
        namespace["_normalized_status_says_plugged_in"], view
    )
    return method, view


def test_manual_start_accepts_the_exact_connected_status_loadpoint():
    """Ticket-57: card-ready exact VIN is manual-start-ready too."""
    method, view = _view([{"vehicle_id": VIN, "is_connected": True}])

    assert asyncio.run(method(view, VIN)) is True


def test_manual_start_does_not_accept_another_or_disconnected_loadpoint():
    method, view = _view([
        {"vehicle_id": "5YJTEST0000000002", "is_connected": True},
        {"vehicle_id": VIN, "is_connected": False},
    ])

    assert asyncio.run(method(view, VIN)) is False


def test_manual_start_asks_ha_tesla_ble_about_a_car_with_no_report_yet(monkeypatch):
    """A sleeping car has no plug entity yet; the entry's own reader decides."""
    method, view = _view([])
    entry = object()
    view._get_powersync_config = lambda: {"ev_provider": "ha_tesla_ble"}
    view._get_powersync_entry = lambda: entry
    answers = {VIN: True, "5YJTEST0000000002": None}
    planner = SimpleNamespace(
        _ha_tesla_ble_plugged_in=lambda _hass, seen, vin: seen is entry and answers[vin],
    )
    method.__globals__["__package__"] = "readiness_pkg"
    for name in ("readiness_pkg", "readiness_pkg.automations"):
        monkeypatch.setitem(sys.modules, name, SimpleNamespace(__path__=[]))
    monkeypatch.setitem(
        sys.modules, "readiness_pkg.automations.ev_charging_planner", planner
    )

    assert asyncio.run(method(view, VIN)) is True
    assert asyncio.run(method(view, "5YJTEST0000000002")) is False
