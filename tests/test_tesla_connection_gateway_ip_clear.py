"""Clearing the Powerwall gateway IP in Configure -> Tesla API connection.

Ticket 215: the options form prefilled the gateway IP with ``default=``. The
Home Assistant frontend omits an emptied optional text field on submit, so
voluptuous filled the old IP back in and the "empty clears local access"
branch was unreachable from the UI. These tests render the real schema with
voluptuous and replay the frontend's submission shape.
"""
from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest
import voluptuous as vol

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components/power_sync"
OLD_IP = "192.168.1.50"


def _namespace():
    tree = ast.parse((COMPONENT / "config_flow.py").read_text())
    flow = next(
        n for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "PowerSyncOptionsFlow"
    )
    step = next(
        n for n in flow.body
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "async_step_tesla_connection"
    )
    module = ast.Module(body=[step], type_ignores=[])
    ns = {
        n.id: n.id.removeprefix("CONF_").lower()
        for n in ast.walk(module) if isinstance(n, ast.Name) and n.id.isupper()
    }
    ns.update(
        Any=object, FlowResult=object, vol=vol,
        TESLA_PROVIDER_POWERSYNC="powersync", TESLA_PROVIDER_TESLEMETRY="teslemetry",
        TESLA_PROVIDER_FLEET_API="fleet_api", TESLA_EV_API_PROVIDER_NONE="none",
        TESLA_EV_API_PROVIDER_FLEET_API="fleet_api",
        TESLA_EV_API_PROVIDER_TESLEMETRY="teslemetry",
        SelectSelector=lambda config: str,
        SelectSelectorConfig=lambda **kwargs: kwargs,
        SelectOptionDict=dict,
        SelectSelectorMode=SimpleNamespace(DROPDOWN="dropdown"),
        normalize_powerwall_gateway_host=lambda value: (value or "").strip(),
        _detect_tesla_ev_integrations=lambda hass: {"tesla_fleet": True, "teslemetry": True},
        _build_tesla_ev_provider_choices=lambda hass: {"none": "None"},
    )
    exec(compile(module, "config_flow.py", "exec"), ns)
    return ns


def _flow(data):
    ns = _namespace()
    entry = SimpleNamespace(entry_id="entry-a", data=dict(data), options={})

    def update(entry, **changes):
        entry.__dict__.update(changes)

    class Flow:
        def __init__(self):
            self.config_entry = entry
            self.reloads = 0
            self.hass = SimpleNamespace(
                config_entries=SimpleNamespace(async_update_entry=update)
            )

        def _schedule_entry_reload(self):
            self.reloads += 1

        def async_create_entry(self, **kwargs):
            return {"type": "create_entry", **kwargs}

        def async_show_form(self, **kwargs):
            return {"type": "form", **kwargs}

        async def async_step_powersync_token(self):
            return {"type": "form", "step_id": "powersync_token"}

    Flow.async_step_tesla_connection = ns["async_step_tesla_connection"]
    return Flow()


def _gateway_key(schema):
    return next(k for k in schema.schema if str(k) == "powerwall_local_ip")


async def _submit(flow, frontend_payload):
    form = await flow.async_step_tesla_connection(None)
    validated = form["data_schema"](frontend_payload)
    return await flow.async_step_tesla_connection(validated)


BASE = {
    "tesla_api_provider": "fleet_api",
    "tesla_energy_site_id": "123",
    "powerwall_local_ip": OLD_IP,
    "powerwall_local_paired": True,
}


@pytest.mark.asyncio
async def test_form_prefills_gateway_ip_without_a_default():
    flow = _flow(BASE)
    form = await flow.async_step_tesla_connection(None)
    key = _gateway_key(form["data_schema"])
    assert key.default is vol.UNDEFINED
    assert key.description == {"suggested_value": OLD_IP}


@pytest.mark.asyncio
async def test_emptied_gateway_field_omitted_by_frontend_clears_local_ip():
    flow = _flow(BASE)
    # The HA frontend drops an emptied optional text field from the payload.
    result = await _submit(
        flow, {"tesla_api_provider": "fleet_api", "tesla_ev_api_provider": "none"}
    )
    assert result["type"] == "create_entry"
    assert "powerwall_local_ip" not in flow.config_entry.data
    # Pairing is kept; only local LAN polling is removed.
    assert flow.config_entry.data["powerwall_local_paired"] is True
    assert flow.reloads == 1


@pytest.mark.asyncio
async def test_powersync_provider_clear_persists_before_token_step():
    flow = _flow({**BASE, "tesla_api_provider": "powersync"})
    result = await _submit(
        flow, {"tesla_api_provider": "powersync", "tesla_ev_api_provider": "none"}
    )
    assert result["step_id"] == "powersync_token"
    assert "powerwall_local_ip" not in flow.config_entry.data


@pytest.mark.asyncio
async def test_unchanged_and_new_gateway_ip_are_saved():
    flow = _flow(BASE)
    await _submit(flow, {
        "tesla_api_provider": "fleet_api", "tesla_ev_api_provider": "none",
        "powerwall_local_ip": OLD_IP,
    })
    assert flow.config_entry.data["powerwall_local_ip"] == OLD_IP
    await _submit(flow, {
        "tesla_api_provider": "fleet_api", "tesla_ev_api_provider": "none",
        "powerwall_local_ip": "192.168.1.60",
    })
    assert flow.config_entry.data["powerwall_local_ip"] == "192.168.1.60"
