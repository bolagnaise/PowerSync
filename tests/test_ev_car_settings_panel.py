"""Per-car EV settings on the Home Assistant EV panel (ticket #480)."""

from __future__ import annotations

import ast
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_dashboard_board import BROWSER_STUBS, STRATEGY_PATH, _run

ROOT = Path(__file__).resolve().parents[1] / "custom_components/power_sync"
VIN_A, VIN_B = "LRW00000000000001", "LRW00000000000002"


@pytest.fixture
def link(monkeypatch):
    for name, path in (("power_sync", ROOT), ("power_sync.automations", ROOT / "automations")):
        package = types.ModuleType(name)
        package.__path__ = [str(path)]
        monkeypatch.setitem(sys.modules, name, package)
    for name in ("power_sync.tesla_ble_mapping", "power_sync.const"):
        # Record the original first so teardown also drops a fresh import.
        monkeypatch.setitem(sys.modules, name, None)
        del sys.modules[name]
    from power_sync import const, tesla_ble_mapping  # noqa: PLC0415

    monkeypatch.setattr(
        tesla_ble_mapping, "resolve_ble_prefixes",
        lambda _hass, config: tesla_ble_mapping.configured_ble_prefixes(config),
    )
    tree = ast.parse((ROOT / "__init__.py").read_text())
    view = next(n for n in tree.body if getattr(n, "name", None) == "VehicleChargingConfigView")
    view.body = [n for n in view.body if getattr(n, "name", None) in {
        "__init__", "_get_powersync_config", "_canonical_vehicle_id", "_ble_vehicle_ids",
        "_control_ignores_profile", "_tesla_setup_available"}]
    namespace = {
        "__package__": "power_sync", "HomeAssistantView": object, "HomeAssistant": object,
        "DOMAIN": "power_sync", "CONF_EV_PROVIDER": const.CONF_EV_PROVIDER,
        "EV_PROVIDER_TESLA_BLE": const.EV_PROVIDER_TESLA_BLE,
    }
    exec(compile(ast.Module(body=[view], type_ignores=[]), "init", "exec"), namespace)  # noqa: S102

    def view_for(provider, prefixes, mapping):
        entry = SimpleNamespace(data={
            const.CONF_EV_PROVIDER: provider,
            const.CONF_TESLA_BLE_ENTITY_PREFIX: prefixes,
            const.CONF_TESLA_BLE_VEHICLE_MAPPING: mapping,
        }, options={})
        hass = SimpleNamespace(config_entries=SimpleNamespace(async_entries=lambda _d: [entry]))
        return namespace["VehicleChargingConfigView"](hass)

    def run(provider, prefixes, mapping, ids):
        return view_for(provider, prefixes, mapping)._ble_vehicle_ids(
            [{"vehicle_id": vehicle_id} for vehicle_id in ids])

    run.const, run.view = const, view_for
    return run


def test_vin_profile_is_linked_to_its_bridge(link):
    ble, both = link.const.EV_PROVIDER_TESLA_BLE, link.const.EV_PROVIDER_BOTH
    mapping = f"{VIN_A}=comet_ble,{VIN_B}=snoopy_ble"
    linked = {VIN_A: "ble_comet_ble", VIN_B: "ble_snoopy_ble"}
    assert link(ble, "comet_ble,snoopy_ble", mapping, [VIN_A, VIN_B]) == linked
    assert link(both, "comet_ble,snoopy_ble", mapping, [VIN_A, VIN_B]) == linked
    # Without a mapping, two bridges never guess which car is which.
    assert link(ble, "comet_ble,snoopy_ble", "", [VIN_A, VIN_B]) == {}
    assert link(ble, "comet_ble,snoopy_ble", "", [VIN_A]) == {}
    assert link(ble, "comet_ble", "", [VIN_A]) == {VIN_A: "ble_comet_ble"}
    assert link(ble, "comet_ble", "", [VIN_A, VIN_B]) == {}
    assert link(ble, "comet_ble", "", ["ble_comet_ble"]) == {}


def test_profiles_control_never_reads_are_marked(link):
    ble, both = link.const.EV_PROVIDER_TESLA_BLE, link.const.EV_PROVIDER_BOTH
    def ignored(provider, prefixes, mapping, vehicle_id):
        return link.view(provider, prefixes, mapping)._control_ignores_profile({"vehicle_id": vehicle_id})
    two = "comet_ble,snoopy_ble"
    assert ignored(ble, two, "", VIN_A) is True
    assert ignored(ble, two, f"{VIN_A}=comet_ble", VIN_A) is False
    assert ignored(ble, two, f"{VIN_A}=comet_ble", VIN_B) is True
    assert ignored(ble, two, "", "ble_comet_ble") is False
    assert ignored(ble, "comet_ble", "", VIN_A) is False
    assert ignored(both, two, "", VIN_A) is False


def test_first_tesla_setup_waits_for_a_configured_charger(link, monkeypatch):
    planner = types.ModuleType("power_sync.automations.ev_charging_planner")
    monkeypatch.setitem(sys.modules, planner.__name__, planner)
    view = link.view(link.const.EV_PROVIDER_TESLA_BLE, "comet_ble", "")
    planner._configured_charger_type = lambda _opts: "tesla"
    assert view._tesla_setup_available([]) is True
    planner._configured_charger_type = lambda _opts: "ocpp"
    assert view._tesla_setup_available([]) is False
    assert view._tesla_setup_available([{"vehicle_id": "byd_1", "provider_only": True}]) is False
    assert view._tesla_setup_available([{"vehicle_id": "ocpp_1"}]) is True


def _panel(script: str) -> dict:
    return _run(
        "const fs = require('fs'); const vm = require('vm');"
        + BROWSER_STUBS
        + "context.CSS = {escape: x => x}; vm.createContext(context);"
        + f"vm.runInContext(fs.readFileSync({json.dumps(str(STRATEGY_PATH))}, 'utf8'), context);"
        + f"const VIN_A = {json.dumps(VIN_A)}, VIN_B = {json.dumps(VIN_B)};"
        + r"""
  const Panel = vm.runInContext('PowerSyncEVPanel', context);
  const copy = x => JSON.parse(JSON.stringify(x));
  const ble = prefix => ({ id: 'ble_' + prefix, vehicle_id: 'ble_' + prefix, vin: null, brand: 'tesla', display_name: 'Tesla BLE (' + prefix + ')' });
  function make(configs, vehicles, loaded = true) {
    const panel = new Panel(), controls = [], posts = [];
    const p = { panel, posts, stored: copy(configs), ignoreWrites: false };
    panel._data = { vehicleConfigs: copy(configs), vehicleConfigsLoaded: loaded, teslaSetupAvailable: true, autoSettings: {}, vehicles };
    panel._scheduleRender = () => {};
    panel._loadData = async () => {};
    panel._cacheKey = () => 'k';
    panel.shadowRoot.querySelectorAll = selector => selector.includes('data-car-input') ? controls : [];
    panel._hass = { callApi: async (method, path, body) => {
      if (method === 'GET') return { success: true, configs: copy(p.stored) };
      posts.push([path, copy(body)]);
      let saved = p.stored.find(c => c.vehicle_id === body.vehicle_id);
      if (p.ignoreWrites) return { success: true, config: copy(saved) };
      if (!saved) p.stored.push(saved = {});
      Object.assign(saved, body);
      return { success: true, config: copy(saved) };
    } };
    p.edit = (id, field, value) => {
      const row = panel._carRows().find(item => item.id === id);
      const listeners = {};
      const input = { dataset: { carInput: id, carField: field }, validity: {}, closest: () => null,
        type: field === 'solar_charging_enabled' ? 'checkbox' : field === 'priority' ? 'select-one' : 'number',
        step: '1', min: field === 'voltage' ? '100' : '1', max: field === 'voltage' ? '500' : '100', value: String(row.values[field]), checked: row.values[field],
        addEventListener: (name, fn) => { listeners[name] = fn; } };
      controls.push(input);
      panel._bindSettingDrafts();
      if (input.type === 'checkbox') input.checked = value; else input.value = String(value);
      listeners.input();
    };
    return p;
  }
  (async () => {
"""
        + script
        + "})().catch(err => { console.error(err); process.exit(1); });"
    )


def test_each_car_is_listed_once_and_telemetry_only_cars_are_left_out():
    out = _panel(r"""
    const vehicles = [ble('comet_ble'), ble('snoopy_ble'), { vehicle_id: 'byd_1', brand: 'byd' }];
    const rows = p => p.panel._carRows().map(row => [row.id, !!row.config, row.values.priority]);
    const fresh = make([], vehicles);
    const linked = make([{ vehicle_id: VIN_A, ble_vehicle_id: 'ble_comet_ble', priority: 1 }, { vehicle_id: 'byd_1', provider_only: true }], vehicles);
    const both = make([{ vehicle_id: VIN_A, ble_vehicle_id: 'ble_comet_ble' }, { vehicle_id: 'ble_comet_ble', priority: 3 }], [ble('comet_ble')]);
    const unread = make([], vehicles, false);
    console.log(JSON.stringify({ fresh: rows(fresh), linked: rows(linked), both: rows(both), unread: rows(unread),
      html: fresh.panel._carSettingsHtml(), saved: both.panel._carSettingsHtml(), none: unread.panel._carSettingsHtml() }));
""")
    assert out["fresh"] == [["ble_comet_ble", False, 1], ["ble_snoopy_ble", False, 2]]
    assert out["linked"] == [[VIN_A, True, 1], ["ble_snoopy_ble", False, 2]]
    assert out["both"] == [["ble_comet_ble", True, 3]]
    assert out["unread"] == [] and out["none"] == ""
    assert "Not saved yet" in out["html"] and "Primary" in out["html"]
    assert "Solar Charging on · Priority 3 · 5–32 A" in out["saved"]


def test_first_save_sends_every_value_shown_and_later_saves_only_the_edit():
    out = _panel(r"""
    const p = make([], [ble('snoopy_ble')]);
    p.edit('ble_snoopy_ble', 'max_amps', 16);
    const first = await p.panel._saveCar('ble_snoopy_ble');
    const drafts = p.panel._settingDrafts.size, notice = p.panel._notice;
    const saved = make([{ vehicle_id: VIN_A, ble_vehicle_id: 'ble_comet_ble', solar_charging_enabled: false, priority: 1, min_amps: 5, max_amps: 32, voltage: 230 }], []);
    const untouched = await saved.panel._saveCar(VIN_A);
    saved.edit(VIN_A, 'solar_charging_enabled', true);
    saved.edit(VIN_A, 'priority', 2);
    const second = await saved.panel._saveCar(VIN_A);
    console.log(JSON.stringify({ first, drafts, notice, posts: p.posts, untouched, second, edits: saved.posts }));
""")
    path = "power_sync/ev/vehicle_config"
    assert out["first"] is True and out["drafts"] == 0
    assert "confirmed by Home Assistant" in out["notice"]["message"]
    assert out["posts"] == [[path, {
        "vehicle_id": "ble_snoopy_ble", "solar_charging_enabled": True, "priority": 1,
        "min_amps": 5, "max_amps": 16, "phases": 1, "voltage": 240,
        "display_name": "Tesla BLE (snoopy_ble)"}]]
    assert out["untouched"] is False and out["second"] is True
    assert out["edits"] == [[path, {"vehicle_id": VIN_A, "solar_charging_enabled": True, "priority": 2}]]


def test_bad_limits_conflicts_and_unconfirmed_saves_are_refused():
    out = _panel(r"""
    const base = { vehicle_id: VIN_A, solar_charging_enabled: true, priority: 1, min_amps: 5, max_amps: 32 };
    const run = async (setup, edits) => {
      const p = make([base], []);
      for (const [field, value] of edits) p.edit(VIN_A, field, value);
      setup(p);
      const ok = await p.panel._saveCar(VIN_A);
      return { ok, posts: p.posts.length, type: p.panel._notice.type, message: p.panel._notice.message };
    };
    const fresh = make([], [ble('comet_ble')]);
    const row = fresh.panel._carRows()[0];
    fresh.stored = [{ ...base, vehicle_id: 'ble_comet_ble' }];
    const raced = await fresh.panel._saveCar('ble_comet_ble', row);
    console.log(JSON.stringify({
      crossed: await run(() => {}, [['min_amps', 20], ['max_amps', 10]]),
      fraction: await run(() => {}, [['max_amps', 10.5]]),
      zero: await run(() => {}, [['max_amps', 0]]),
      conflict: await run(p => { p.stored[0].max_amps = 24; }, [['max_amps', 16]]),
      deleted: await run(p => { p.stored = []; }, [['max_amps', 16]]),
      ignored: await run(p => { p.ignoreWrites = true; }, [['max_amps', 16]]),
      raced, racedPosts: fresh.posts.length }));
""")
    for name, posts in {"crossed": 0, "fraction": 0, "zero": 0, "conflict": 0, "deleted": 0, "ignored": 1}.items():
        assert (out[name]["ok"], out[name]["type"], out[name]["posts"]) == (False, "error", posts), name
    assert "minimum charge rate" in out["crossed"]["message"]
    assert out["raced"] is False and out["racedPosts"] == 0


def test_first_save_keeps_the_smart_schedule_charger_and_setup_can_be_withheld():
    out = _panel(r"""
    const p = make([], [ble('snoopy_ble')]);
    p.panel._data.autoSettings = { ble_snoopy_ble: { min_charge_amps: 6, max_charge_amps: 16, phases: 3, voltage: 230,
      charger_type: 'generic', charger_switch_entity: 'switch.wallbox', charger_amps_entity: null } };
    const ok = await p.panel._saveCar('ble_snoopy_ble');
    const alias = make([{ vehicle_id: VIN_A, min_charge_amps: 5, max_charge_amps: 32 }], []);
    alias.edit(VIN_A, 'max_amps', 16);
    const aliased = await alias.panel._saveCar(VIN_A);
    const count = change => { const q = make([], [ble('snoopy_ble')]); Object.assign(q.panel._data, change); return q.panel._carRows().length; };
    const stale = make([{ vehicle_id: VIN_A, priority: 1, control_ignored: true }], [ble('snoopy_ble')]);
    console.log(JSON.stringify({ ok, post: p.posts[0][1], aliased, alias: alias.posts[0][1],
      charger: count({ teslaSetupAvailable: false }), noSmart: count({ autoSettings: null }),
      stale: stale.panel._carRows().map(row => [row.id, row.values.priority]) }));
""")
    assert out["ok"] is True and out["aliased"] is True
    assert out["post"] == {
        "vehicle_id": "ble_snoopy_ble", "solar_charging_enabled": True, "priority": 1,
        "min_amps": 6, "max_amps": 16, "phases": 3, "voltage": 230,
        "charger_type": "generic", "charger_switch_entity": "switch.wallbox",
        "display_name": "Tesla BLE (snoopy_ble)"}
    assert out["alias"] == {"vehicle_id": VIN_A, "max_amps": 16, "max_charge_amps": 16}
    assert out["charger"] == 0 and out["noSmart"] == 0
    assert out["stale"] == [["ble_snoopy_ble", 1]]


def test_generated_bluetooth_names_show_only_the_car():
    out = _panel(r"""
    const name = vm.runInContext('evCarName', context);
    const fresh = make([], [ble('comet_ble'), ble('snoopy_ble')]);
    console.log(JSON.stringify({
      names: ['Tesla BLE (comet_ble)', 'Tesla BLE (ble_slater)', 'Tesla BLE (Model Y Ble)', 'Tesla BLE (tesla_ble)', 'My comet_ble', '', null].map(name),
      html: fresh.panel._carSettingsHtml(),
      label: fresh.panel._loadpointLabel({ vehicle_name: 'Tesla BLE (comet_ble)' }) }));
""")
    assert out["names"] == ["Comet", "Slater", "Model Y", "Tesla BLE (tesla_ble)", "My comet_ble", "", None]
    assert ">Comet<" in out["html"] and ">Snoopy<" in out["html"]
    assert "Tesla BLE (" not in out["html"]
    assert out["label"] == "Comet"
