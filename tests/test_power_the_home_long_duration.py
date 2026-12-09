"""Manual timed battery controls accept presets up to 12 hours.

Owner directive (ticket #452, 2026-12-09): one-off hot-day decisions use the
manual Power the home control, extended to 12 hours; a follow-up directive
extended every Run for control (Hold charge, Charge, Discharge) to 12 hours.
Hold charge and Power the home are timer-only; manual charge/discharge already
accept 1-1440 minutes with brand preflight limits.
"""
from __future__ import annotations

import ast
import logging
from pathlib import Path

import pytest

from conftest import load_source_node

ROOT = Path(__file__).resolve().parents[1]
INIT_PATH = ROOT / "custom_components/power_sync/__init__.py"
CONST_PATH = ROOT / "custom_components/power_sync/const.py"


def _const(name):
    ns: dict = {}
    for node in ast.parse(CONST_PATH.read_text()).body:
        if isinstance(node, ast.Assign) and any(
            getattr(t, "id", None) in {"DISCHARGE_DURATIONS", "SELF_CONSUMPTION_DURATIONS",
                                       "HOLD_SOC_DURATIONS", "DEFAULT_DISCHARGE_DURATION"} for t in node.targets):
            exec(compile(ast.Module(body=[node], type_ignores=[]), str(CONST_PATH), "exec"), ns)
    return ns[name]


def _duration_resolver(handler: str):
    """Load the real duration parsing statements of a service handler."""
    fn = load_source_node(INIT_PATH, handler, parent="async_setup_entry")
    body = fn.body
    start = next(i for i, n in enumerate(body) if isinstance(n, ast.Assign)
                 and getattr(n.targets[0], "id", None) == "raw_duration")
    end = next(i for i, n in enumerate(body) if i > start and isinstance(n, ast.If)
               and isinstance(n.test, ast.Compare) and isinstance(n.test.ops[0], ast.NotIn))
    resolver = ast.parse("def resolve(call):\n    pass").body[0]
    resolver.body = body[start:end + 1] + [ast.parse("return duration").body[0]]
    ns = {name: _const(name) for name in ("DISCHARGE_DURATIONS", "SELF_CONSUMPTION_DURATIONS",
                                          "HOLD_SOC_DURATIONS", "DEFAULT_DISCHARGE_DURATION")}
    ns["_LOGGER"] = logging.getLogger(__name__)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[resolver], type_ignores=[])),
                 str(INIT_PATH), "exec"), ns)
    return lambda value: ns["resolve"](type("Call", (), {"data": {"duration": value}})())


def test_self_consumption_durations_extend_to_twelve_hours_without_changing_optimizer_list():
    assert _const("DISCHARGE_DURATIONS")[-1] == 240
    longs = _const("SELF_CONSUMPTION_DURATIONS")
    assert longs[: len(_const("DISCHARGE_DURATIONS"))] == _const("DISCHARGE_DURATIONS")
    assert {480, 720} <= set(longs) and max(longs) == 720


@pytest.mark.parametrize("value,expected", [("720", 720), (480, 480), ("300", 300),
                                            ("240", 240), ("721", 30), ("250", 30), ("bad", 30)])
def test_power_the_home_service_keeps_long_presets(value, expected):
    assert _duration_resolver("handle_set_self_consumption")(value) == expected


@pytest.mark.parametrize("value,expected", [("720", 720), (480, 480), ("240", 240),
                                            ("721", 30), ("250", 30), ("bad", 30)])
def test_hold_charge_service_keeps_long_presets(value, expected):
    assert _duration_resolver("handle_hold_battery_soc")(value) == expected


def test_manual_charge_and_discharge_accept_twelve_hours():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "fdd", ROOT / "custom_components/power_sync/force_discharge_duration.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.resolve_manual_force_duration({"duration": "720"}, {}, "UTC") == 720
    assert mod.resolve_manual_force_duration({"duration": "480"}, {}, "UTC") == 480


def test_services_yaml_offers_twelve_hour_power_the_home():
    import yaml
    services = yaml.safe_load((ROOT / "custom_components/power_sync/services.yaml").read_text())
    values = [int(o["value"]) for o in
              services["set_self_consumption"]["fields"]["duration"]["selector"]["select"]["options"]]
    assert set(values) <= set(_const("SELF_CONSUMPTION_DURATIONS"))
    assert values[-1] == 720


def test_dashboard_twelve_hour_chip_runs_every_timed_control():
    from test_dashboard_board import _run_board

    out = _run_board(r"""
  const calls = [], toasts = [];
  const st = (state, attributes = {}) => ({ state, attributes, last_updated: 'x' });
  const card = new T.PsControlsCard();
  card.config = { entities: { mode: 'sensor.mode', chargeDuration: 'select.charge' } };
  card.hass = { states: { 'sensor.mode': st('normal'),
      'select.charge': st('30', { options: ['5', '15', '30', '60', '120', '240'] }) },
    locale: {}, config: {}, callApi: async () => null,
    callService: async (domain, service, data) => { calls.push([service, data]); } };
  card._toast = m => toasts.push(m);
  const durations = card._durations();
  const chip = m => card._onClick({ target: { closest: s => (s === 'button[data-min]' ? { dataset: { min: String(m) } } : null) } });
  const press = kind => { const e = { target: { closest: s => (s === 'button[data-kind]' ? { dataset: { kind } } : null) } }; card._onClick(e); card._onClick(e); };
  chip(720);
  press('hold'); press('charge'); press('discharge'); press('self');
  chip(480); press('hold');
  setTimeout(() => console.log(JSON.stringify({ durations, calls, toasts })), 20);
""")
    assert out["durations"][-2:] == [480, 720]
    assert out["calls"] == [["hold_battery_soc", {"duration": "720"}],
                            ["force_charge", {"duration": "720"}],
                            ["force_discharge", {"duration": "720"}],
                            ["set_self_consumption", {"duration": "720"}],
                            ["hold_battery_soc", {"duration": "480"}]]
    assert not any("Power the home only" in t for t in out["toasts"])
