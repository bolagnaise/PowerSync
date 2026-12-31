"""Regression tests for the approved dashboard board (power-sync-dashboard.js).

The strategy hands every card to <power-sync-board>; these tests run the real
frontend sources under node with minimal browser stubs.
"""

from __future__ import annotations

import json
import re
from datetime import timedelta
from pathlib import Path
import subprocess
import pytest

from test_current_export_reserve_decision import clock, opt_module


FRONTEND = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "power_sync"
    / "frontend"
)
STRATEGY_PATH = FRONTEND / "power-sync-strategy.js"
BOARD_PATH = FRONTEND / "power-sync-dashboard.js"

# Browser globals both files touch at load time.
BROWSER_STUBS = r"""
  const registry = new Map();
  class StubElement {
    constructor() { this.style = { setProperty() {} }; this.dataset = {}; this.classList = { add() {}, remove() {}, toggle() {} }; }
    attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; }
    addEventListener() {} removeEventListener() {} setAttribute() {} getAttribute() { return null; } appendChild() {} dispatchEvent() {}
    querySelector() { return null; } querySelectorAll() { return []; }
  }
  const context = {
    console, Date, Math, JSON, Promise, Number, String, Array, Object, Set, Map, URL, Intl, setTimeout, clearTimeout, queueMicrotask,
    HTMLElement: StubElement, CustomEvent: class { constructor(type, init = {}) { this.type = type; Object.assign(this, init); } },
    customElements: {
      define: (name, cls) => registry.set(name, cls),
      get: name => (context.__boardMissing && name === 'power-sync-board' ? undefined : registry.get(name)),
    },
    window: {}, document: { getElementById: () => null, createElement: () => new StubElement(), head: { appendChild() {} } },
    requestAnimationFrame: fn => fn(), getComputedStyle: () => ({ getPropertyValue: () => '' }),
    localStorage: (() => { const s = {}; return { getItem: k => (k in s ? s[k] : null), setItem: (k, v) => { s[k] = String(v); }, removeItem: k => { delete s[k]; } }; })(),
  };
  context.window.localStorage = context.localStorage;
  context.globalThis = context;
"""


def _run(script: str) -> dict:
    result = subprocess.run(
        ["node", "-e", script], check=True, capture_output=True, text=True
    )
    return json.loads(result.stdout.strip().splitlines()[-1])


def _strategy_script(board_missing: bool) -> str:
    return (
        "const fs = require('fs'); const vm = require('vm');"
        + BROWSER_STUBS
        + f"context.__boardMissing = {'true' if board_missing else 'false'};"
        + r"""
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
  // The board module registers <power-sync-board>; stand in for it here.
  context.customElements.define('power-sync-board', class {});
  const s = (state, attributes = {}) => ({ state: String(state), attributes, last_updated: '2026-10-30T03:00:00Z' });
  const states = {
    'sensor.power_sync_battery_level': s(69, { unit_of_measurement: '%' }),
    'sensor.power_sync_battery_power': s(-10.9, { unit_of_measurement: 'kW' }),
    'sensor.power_sync_solar_power': s(0, { unit_of_measurement: 'kW' }),
    'sensor.power_sync_grid_power': s(14.7, { unit_of_measurement: 'kW' }),
    'sensor.power_sync_home_load': s(3.8, { unit_of_measurement: 'kW' }),
    'sensor.power_sync_current_import_price': s(0, { unit_of_measurement: 'AUD/kWh' }),
    'sensor.power_sync_current_export_price': s(0, { unit_of_measurement: 'AUD/kWh' }),
    'sensor.power_sync_optimization_status': s('active'),
    'sensor.power_sync_battery_mode': s('normal'),
    'sensor.power_sync_tariff_schedule': s('PEAK (51.00c)', { plan_name: 'FOUR4FREE', utility: 'GloBird', schedule: [] }),
    'sensor.power_sync_daily_solar_energy': s(0, { unit_of_measurement: 'kWh' }),
    'sensor.power_sync_daily_grid_import': s(49.1, { unit_of_measurement: 'kWh' }),
    'sensor.power_sync_daily_export_earnings': s(0.75),
    'sensor.power_sync_lifetime_solar_energy': s(16074.7, { unit_of_measurement: 'kWh' }),
    'sensor.power_sync_firmware': s('26.34.2'),
    'number.power_sync_backup_reserve': s(100, { min: 0, max: 100, step: 1 }),
    'select.power_sync_operation_mode': s('autonomous', { options: ['self_consumption', 'autonomous', 'backup'] }),
    'select.power_sync_force_charge_duration': s('30', { options: ['15', '30', '60'] }),
    'switch.power_sync_monitoring_mode': s('on'),
    'switch.power_sync_optimization_enabled': s('on'),
    'switch.power_sync_controlled_calibration': s('off'),
  };
  const hass = {
    states,
    callWS: async ({ type }) => {
      if (type === 'lovelace/resources') return [{ url: '/power_sync/frontend/power-sync-strategy.js?v=2.12.1558.1', type: 'module' }];
      if (type === 'config/entity_registry/list') {
        return Object.keys(states).filter(id => !id.startsWith('sensor.')).map(entity_id => ({
          entity_id, platform: 'power_sync', unique_id: `entry_${entity_id.split('.power_sync_')[1]}`,
        }));
      }
      return [];
    },
  };
  const Strategy = vm.runInContext('PowerSyncStrategy', context);
  Strategy.generate({}, hass).then(result => {
    const view = result.views[0];
    const top = view.cards[0];
    const cards = top.cards || [];
    console.log(JSON.stringify({
      type: top.type,
      legacySupport: (top.columns || [view.cards]).flat().filter(c => c.type === 'custom:ps-support-card').length,
      keys: cards.map(c => c.key),
      wide: cards.filter(c => c.size === 'wide').map(c => c.key),
      natives: [...new Set(cards.map(c => c.native).filter(Boolean))],
      missingRender: cards.filter(c => !c.native && !c.card).map(c => c.key),
      optRows: (cards.find(c => c.key === 'optset')?.config.rows || []).map(r => r.entity),
      optCard: (({ native, title, config }) => ({ native, title, entities: config.entities, groups: config.rows.map(r => [r.entity, r.group, r.kind]) }))(cards.find(c => c.key === 'optset') || { config: { rows: [] } }),
      evSettings: cards.find(c => c.key === 'evset') || null,
      pwRows: (cards.find(c => c.key === 'pwset')?.config.rows || []).map(r => r.entity),
      controls: cards.find(c => c.key === 'controls')?.config.entities || null,
      controlsAdvanced: cards.find(c => c.key === 'controls')?.config.advanced || false,
      nowEntities: cards.find(c => c.key === 'now')?.config.entities || null,
      planEntities: cards.find(c => c.key === 'plan')?.config.entities || null,
      tariffEntities: cards.find(c => c.key === 'tariff')?.config.entities || null,
      todayEntities: cards.find(c => c.key === 'today')?.config.entities || null,
      detailEntities: ['now', 'today', 'energy'].map(k => { const c = cards.find(x => x.key === k)?.config; return c ? (k === 'now' ? c.entities : c.detail) : null; }),
      tariffMeta: cards.find(c => c.key === 'tariff')?.meta || null,
    }));
  }).catch(err => { console.error(err); process.exit(1); });
"""
    )


def test_generate_hands_every_card_to_the_board():
    out = _run_strategy(board_missing=False)
    assert out["type"] == "custom:power-sync-board"
    keys = out["keys"]
    assert len(keys) == len(set(keys)), "card keys must be unique"
    for key in ("now", "plan", "controls", "tariff", "today", "pwset", "optset",
                "prices", "energy", "bp48", "sl48", "status", "lifetime"):
        assert key in keys, key
    # The load totals moved into the Solar and load forecast card.
    assert "forecast" not in keys
    assert out["wide"] == ["now", "plan"]
    assert out["missingRender"] == []
    # Native cards used must all be defined by the board module.
    board_source = BOARD_PATH.read_text()
    for tag in out["natives"]:
        assert f"'{tag}':" in board_source, tag
    assert "switch.power_sync_monitoring_mode" in out["optRows"]
    assert "switch.power_sync_optimization_enabled" in out["optRows"]
    assert out["optCard"]["native"] == "ps-optimizer-card"
    assert out["optCard"]["title"] == "Optimiser settings"
    assert out["optCard"]["entities"]["enabled"] == "switch.power_sync_optimization_enabled"
    assert out["optCard"]["entities"]["monitoring"] == "switch.power_sync_monitoring_mode"
    assert ["switch.power_sync_monitoring_mode", "main", "switch"] in out["optCard"]["groups"]
    # Tesla's Controlled Calibration switch is announced as an optimiser
    # setting, so the settings card must list it.
    assert [
        "switch.power_sync_controlled_calibration", "tuning", "switch"
    ] in out["optCard"]["groups"]
    assert "select.power_sync_operation_mode" in out["pwRows"]
    assert out["controls"]["mode"] == "sensor.power_sync_battery_mode"
    assert out["nowEntities"]["exportEarnings"] == "sensor.power_sync_daily_export_earnings"
    assert out["controls"]["chargeDuration"] == "select.power_sync_force_charge_duration"
    assert out["tariffMeta"] == "GloBird FOUR4FREE"
    assert out["planEntities"]["exportEarnings"] == "sensor.power_sync_daily_export_earnings"
    assert out["planEntities"]["mode"] == "sensor.power_sync_battery_mode"
    # Measured history can only label solar charging when the plan card gets solar.
    assert out["planEntities"]["solar"] == "sensor.power_sync_solar_power"
    assert out["tariffEntities"]["exportEarnings"] == "sensor.power_sync_daily_export_earnings"


def test_generate_falls_back_to_classic_layout_without_board():
    out = _run_strategy(board_missing=True)
    assert out["type"] == "custom:power-sync-layout"


def _run_strategy(
    board_missing: bool, *, solar_entity: str | None = None,
    optimizer: bool = True, admin: bool = False, extra_setup: str = ""
) -> dict:
    script = _strategy_script(board_missing)
    setup = extra_setup
    script = script.replace("    states,", f"    user: {{ is_admin: {str(admin).lower()} }}, states,")
    if solar_entity:
        setup += f"states[{json.dumps(solar_entity)}] = s('off');"
    if not optimizer:
        setup += "delete states['sensor.power_sync_optimization_status'];"
    script = script.replace("  const hass = {", setup + "  const hass = {")
    # Renamed entities retain their registry unique ID.
    if solar_entity:
        script = script.replace(
            "unique_id: `entry_${entity_id.split('.power_sync_')[1]}`",
            f"unique_id: entity_id === {json.dumps(solar_entity)} ? 'entry_solar_surplus_ev_charging' : `entry_${{entity_id.split('.power_sync_')[1]}}`",
        )
    result = subprocess.run(
        ["node", "-e", script, str(STRATEGY_PATH)],
        check=True, capture_output=True, text=True,
    )
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_solar_surplus_has_no_duplicate_dashboard_toggle():
    for optimizer in (True, False):
        entity = "switch.power_sync_solar_surplus_ev_charging"
        out = _run_strategy(False, solar_entity=entity, optimizer=optimizer)
        assert out["evSettings"] is None
        assert entity not in out["optRows"]
        assert "ev" in out["keys"]


def test_amber_forecast_accuracy_card_shows_while_still_collecting():
    """Ticket #191: the hit rate is unknown until a forecast spike settles.

    The card must appear straight after updating so it can say it is
    collecting, rather than staying hidden until the first spike resolves.
    """
    entity = "sensor.power_sync_amber_forecast_accuracy"
    for state, shown in (("unknown", True), ("67", True)):
        out = _run_strategy(False, extra_setup=f"states[{json.dumps(entity)}] = s({json.dumps(state)});")
        assert ("fcacc" in out["keys"]) is shown, state
    assert "fcacc" not in _run_strategy(False)["keys"]


def _board_script(body: str) -> str:
    return (
        "const fs = require('fs'); const vm = require('vm');"
        + BROWSER_STUBS
        + r"""
  vm.createContext(context);
  const src = fs.readFileSync(process.argv[1], 'utf8').replace(/^export \{[^}]*\};?\s*$/m, '');
  vm.runInContext(src + '\n;globalThis.__t = { PowerSyncBoard, PsSettingsDialog, PS_SETTING_EDITORS, psGroupedFieldsHtml, PsSettingsCard, PsTodayCard, PsNowCard, PsTariffCard, psExportOffer, PsPlanCard, PsControlsCard, PsInverterControlsCard, PsCurtailmentCard, psUntilPreview, psSchedule, psWindows, psActionKey, PS_LAYOUT_KEY, PS_DEFAULT_LAYOUT, psChartValue, psChart, psBars, PsPricesCard, PsEnergyCard, PsSolarLoadCard, PsBatteryPlanCard, psApiCache, psPlannedRunEnd, psBatteryControl, PsOptimizerCard, psOptimizerStatus, psOptimizerAccess, psCommandFailureChip, psForecastSeries, psShownCars, PsDetailDialog, psRollingRange, psShiftDate, psCalibrationReserveNote };', context);
  const T = context.__t;
"""
        + body
    )


def _run_board(body: str) -> dict:
    result = subprocess.run(
        ["node", "-e", _board_script(body), str(BOARD_PATH)],
        check=True, capture_output=True, text=True, timeout=20,
    )
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_layout_places_every_present_card_exactly_once():
    out = _run_board(r"""
  const board = Object.create(T.PowerSyncBoard.prototype);
  const keys = ['now', 'plan', 'controls', 'scene', 'tariff', 'today', 'ev', 'details-grid', 'status'];
  board._config = { cards: keys.map(key => ({ key, title: key, size: ['now', 'plan'].includes(key) ? 'wide' : undefined })) };
  const result = {};
  for (const n of [1, 2, 3]) {
    const m = board._layoutFor(n);
    const placed = m.lanes.flat().filter(k => keys.includes(k));
    result[n] = { wide: m.wide, lanes: m.lanes.length, placed: placed.sort(), dupes: placed.length !== new Set(placed).size };
  }
  // A saved layout with a stale key and a duplicate must still place each card once.
  context.localStorage.setItem(T.PS_LAYOUT_KEY, JSON.stringify({ 2: { wide: ['plan', 'now'], lanes: [['status', 'gone', 'status'], ['controls']] } }));
  const saved = board._layoutFor(2);
  result.saved = { wide: saved.wide, first: saved.lanes[0][0], flat: saved.lanes.flat().filter(k => keys.includes(k)).sort() };
  console.log(JSON.stringify(result));
""")
    std = sorted(["controls", "scene", "tariff", "today", "ev", "details-grid", "status"])
    for n in ("1", "2", "3"):
        assert out[n]["wide"] == ["now", "plan"]
        assert out[n]["lanes"] == int(n)
        assert out[n]["placed"] == std
        assert out[n]["dupes"] is False
    assert out["saved"]["wide"] == ["plan", "now"]
    assert out["saved"]["first"] == "status"
    assert out["saved"]["flat"] == std


def test_schedule_actions_and_windows():
    out = _run_board(r"""
  const t0 = Date.parse('2026-10-30T03:00:00Z');
  const ts = Array.from({ length: 8 }, (_, i) => new Date(t0 + i * 30 * 60000).toISOString());
  const data = { schedule: {
    timestamps: ts,
    soc: [0.5, 0.55, 0.6, 0.6, 0.6, 0.58, 0.5, 0.5],
    charge_w: [3000, 3000, 0, 0, 0, 0, 0, 0],
    discharge_w: [0, 0, 0, 0, 1000, 2000, 5000, 0],
    battery_consume_w: [0, 0, 0, 0, 1000, 2000, 0, 0],
    battery_export_w: [0, 0, 0, 0, 0, 0, 5000, 0],
    ev_charging_w: [0, 7000, 0, 0, 0, 0, 0, 0],
    import_price: [0, 0, 0.31, 0.31, 0.51, 0.51, 0.51, 0.31],
    export_price: [0, 0, 0, 0, 0.1, 0.1, 0.45, 0],
  } };
  const { rows, interval } = T.psSchedule(data);
  const charge = T.psWindows(rows, interval, 'charge', t0);
  console.log(JSON.stringify({
    interval,
    acts: rows.map(r => r.act),
    soc0: rows[0].soc, imp: rows[4].imp, ev: rows[1].evKw,
    charge: charge.map(w => [w.start === t0, (w.end - w.start) / 60000]),
    keys: ['charge', 'force_discharge', 'idle', 'self_consumption', 'export', ''].map(T.psActionKey),
  }));
""")
    assert out["interval"] == 30
    assert out["acts"] == ["charge", "charge", "hold", "hold", "self", "self", "export", "hold"]
    assert out["soc0"] == 50
    assert abs(out["imp"] - 51) < 1e-9
    assert out["ev"] == 7
    assert out["charge"] == [[True, 60]]
    assert out["keys"] == ["charge", "self", "hold", "self", "export", ""]


def test_plan_window_shows_varying_targets_instead_of_only_peak_power():
    """Ticket 155: a 100 W slot inside a 5 kW run must remain visible."""
    out = _run_board(r"""
  const start = Math.ceil(Date.now() / 3600000) * 3600000;
  function render(powers, kind = 'export') {
    const ts = powers.map((_, i) => new Date(start + i * 300000).toISOString());
    const zeros = powers.map(() => 0);
    const data = { enabled: true, schedule: {
      timestamps: ts, soc: powers.map((_, i) => 0.8 - i * 0.01),
      charge_w: kind === 'export' ? zeros : powers,
      discharge_w: kind === 'export' ? powers : zeros,
      battery_export_w: kind === 'export' ? powers : zeros,
      battery_consume_w: zeros,
      grid_import_w: kind === 'charge' ? powers : zeros,
      import_price: powers.map(() => 0.45), export_price: powers.map(() => 0.27),
    } };
    const card = new T.PsPlanCard();
    card._hass = { states: {}, locale: { time_format: '24' }, config: { currency: 'AUD' } };
    card._config = { entities: {} };
    card._api = () => data;
    card._loadHistory = () => {};
    card.querySelector = () => ({ addEventListener() {} });
    card._render();
    return card.innerHTML.match(/<div class="d">([^<]*)<\/div>/g);
  }
  console.log(JSON.stringify({
    variable: render([5000, 100.13731406, 100.12845288, 5000]),
    constant: render([5000, 5000, 5000]),
    rounding: render([5000, 4999.98, 4999.97]),
    charge: render([2000, 5000, 3000], 'charge'),
    solar: render([200, 1000, 500], 'solar'),
  }));
""")
    assert "100 W–5.0 kW" in out["variable"][0]
    assert "0.85 kWh" in out["variable"][0]
    assert "5.0 kW" in out["constant"][0] and "–" not in out["constant"][0]
    assert "5.0 kW" in out["rounding"][0] and "–" not in out["rounding"][0]
    assert "2.0 kW–5.0 kW" in out["charge"][0]
    assert "200 W–1.0 kW" in out["solar"][0]


def test_plan_separates_solar_charge_from_paid_grid_share_and_capped_export_value():
    """Ticket 133: natural solar at 8am must not become paid grid charging.

    Premium export quota affects earnings, while the energy row retains the
    full planned export. Exercise the actual plan renderer as well as its rows.
    """
    out = _run_board(r"""
  const start = Math.ceil(Date.now() / 3600000) * 3600000;
  const ts = Array.from({ length: 6 }, (_, i) => new Date(start + i * 1800000).toISOString());
  const data = {
    enabled: true, current_action: 'self_consumption',
    next_actions: [{ action: 'charge', timestamp: ts[2] }],
    daily_cost_breakdown: { zerohero: {
      status: 'enabled', bonus_export_cap_kwh: 15,
      bonus_export_kwh_remaining: 5, bonus_export_kwh_used: 10,
    } },
    schedule: {
      timestamps: ts, soc: [0.4, 0.45, 0.5, 0.55, 0.6, 0.5],
      charge_w: [4000, 4000, 6000, 6000, 0, 0],
      discharge_w: [0, 0, 0, 0, 10000, 10000],
      battery_consume_w: [0, 0, 0, 0, 0, 0],
      battery_export_w: [0, 0, 0, 0, 10000, 10000],
      grid_import_w: [0, 0, 2000, 2000, 0, 0],
      import_price: Array(6).fill(0.4), export_price: Array(6).fill(0.1),
      export_value_price: [0.1, 0.1, 0.1, 0.1, 0.1, 0.02],
    },
  };
  const card = new T.PsPlanCard();
  card._hass = { states: {}, locale: { time_format: '24' }, config: { currency: 'AUD' } };
  card._config = { entities: {} };
  card._api = () => data;
  card._loadHistory = () => {};
  card.querySelector = () => ({ addEventListener() {} });
  card._render();
  const { rows, interval } = T.psSchedule(data);
  console.log(JSON.stringify({
    acts: rows.map(r => r.act), html: card.innerHTML,
    firstBand: card._model.act(card._model.plan[0].h + 0.01),
    solar: T.psWindows(rows, interval, 'solar', start).map(w => (w.end - w.start) / 60000),
  }));
""")
    assert out["acts"] == ["solar", "solar", "charge", "charge", "export", "export"]
    assert out["solar"] == [60]
    assert out["firstBand"] == "solar"
    assert '<span>Current control</span><b>Self-consumption' in out["html"]
    assert '<span>Now</span><b>Power the home' not in out["html"]
    windows = out["html"].split('<div class="win">')[1:]
    assert len(windows) == 3
    assert "Solar charge" in windows[0] and "4.0 kWh" in windows[0]
    assert "A$0.00" in windows[0] and "40.0 c avg" not in windows[0]
    assert "6.0 kWh" in windows[1] and "2.0 kWh from grid" in windows[1]
    assert "A$0.80" in windows[1]
    assert "10.0 kWh" in windows[2] and "A$0.60" in windows[2]
    assert "6.0 c avg" in windows[2]
    assert "Super Export bonus cap" in out["html"] and "15.0 kWh/day" in out["html"]
    assert "5.0 kWh remaining today" in out["html"]
    assert "not total export" in out["html"]


@pytest.mark.parametrize("start,expected_left,expected_width", [
    ("13:30", "56.2500", "10.4167"),
    ("00:00", "0.0000", "66.6667"),
])
def test_tariff_ribbon_uses_clock_positions_for_partial_cosy_day(start, expected_left, expected_width):
    out = _run_board(r"""
  const card = new T.PsTariffCard();
  card._hass = {config: {currency: 'GBP', time_zone: 'UTC'}, states: {
    tariff: {state: 'off_peak', attributes: {schedule: [
      {time: 'START', date_label: 'Today', buy: 0.141, sell: 0},
      {time: '16:00', date_label: 'Today', buy: 0.432, sell: 0},
      {time: '19:00', date_label: 'Today', buy: 0.288, sell: 0},
      {time: '22:00', date_label: 'Today', buy: 0.141, sell: 0},
    ]}}
  }};
  card._config = {entities: {tariff: 'tariff'}};
  card._render();
  console.log(JSON.stringify({html: card.innerHTML}));
""".replace("START", start))
    html = out["html"]
    assert f"left:{expected_left}%;width:{expected_width}%;" in html
    assert "left:66.6667%;width:12.5000%;" in html
    assert "left:79.1667%;width:12.5000%;" in html
    assert "left:91.6667%;width:8.3333%;" in html
    assert '<span class="i">14.1</span>' in html
    assert '<span class="i">43.2</span>' in html


def test_tariff_spike_keeps_all_schedule_rates_in_minor_units():
    out = _run_board(r"""
  const card = new T.PsTariffCard();
  card._hass = {config: {currency: 'AUD', time_zone: 'UTC'}, states: {
    tariff: {state: 'peak', attributes: {schedule: [
      {time: '21:00', date_label: 'Today', buy: 2.7, sell: 0.2},
      {time: '21:30', date_label: 'Today', buy: 0.246, sell: 0.132},
      {time: '22:30', date_label: 'Today', buy: -0.035, sell: -0.012},
    ]}}
  }};
  card._config = {entities: {tariff: 'tariff'}};
  card._render();
  console.log(JSON.stringify({html: card.innerHTML}));
""")
    html = out["html"]
    assert '<span class="i">270.0</span><span class="e">20.0</span>' in html
    assert '<span class="i">24.6</span><span class="e">13.2</span>' in html
    assert '<span class="i">-3.5</span><span class="e">-1.2</span>' in html


def test_tariff_highlights_home_assistant_clock_when_browser_is_elsewhere():
    out = _run_board(r"""
  class FixedDate extends Date {
    constructor(...args) { super(...(args.length ? args : ['2026-11-19T01:00:00Z'])); }
    static now() { return new FixedDate().getTime(); }
  }
  context.Date = FixedDate;
  const card = new T.PsTariffCard();
  card._hass = {config: {currency: 'AUD', time_zone: 'Australia/Adelaide'},
    locale: {language: 'en-GB', time_format: '24'}, states: {
      tariff: {state: 'free', attributes: {current_time: '11:30', schedule: [
        {time: '00:00', buy: 0.352, sell: 0.05},
        {time: '11:00', buy: 0, sell: 0.05},
        {time: '14:00', buy: 0.352, sell: 0.05},
      ]}},
    },
  };
  card._config = {entities: {tariff: 'tariff'}};
  card._render();
  console.log(JSON.stringify({html: card.innerHTML}));
""")
    assert "Free, now" in out["html"]
    assert "11:00–14:00, ends in 2 h 30 min" in out["html"]


def test_tariff_shows_configured_covau_windows_when_standard_rates_apply():
    out = _run_board(r"""
  const card = new T.PsTariffCard();
  card._hass = {config: {currency: 'AUD', time_zone: 'UTC'}, states: {
    tariff: {state: 'shoulder', attributes: {
      schedule: [{time: '00:00', buy: 0.352, sell: 0.05}],
      unavailable_quota_windows: {
        import: {start: '11:00', end: '14:00', reason: 'unverified'},
        export: {start: '18:00', end: '21:00', reason: 'exhausted'},
      },
    }},
  }};
  card._config = {entities: {tariff: 'tariff'}};
  card._render();
  console.log(JSON.stringify({html: card.innerHTML}));
""")
    assert "Free import (11:00–14:00) · remaining allowance could not be verified" in out["html"]
    assert "Premium export (18:00–21:00) · today’s allowance is used up" in out["html"]
    assert '<span class="i">35.2</span>' in out["html"]


def test_tariff_names_distinguish_agl_reward_by_export_rate():
    out = _run_board(r"""
  const tou = [
    {period: 'OFF_PEAK', buy: 6.6, sell: 2},
    {period: 'PEAK_2', buy: 45, sell: 2},
    {period: 'PEAK_2_AGL_REWARD', buy: 45, sell: 27},
    {period: 'PEAK', buy: 45.4, sell: 2},
    {period: 'PEAK_AGL_REWARD', buy: 45.4, sell: 27},
    {period: 'SHOULDER', buy: 24, sell: 2},
  ];
  const attrs = {tou_schedule: tou, schedule: [
    {time: '00:00', buy: 0.24, sell: 0.02},
    {time: '11:00', buy: 0.066, sell: 0.02},
    {time: '15:00', buy: 0.45, sell: 0.02},
    {time: '17:00', buy: 0.454, sell: 0.27},
    {time: '21:00', buy: 0.24, sell: 0.02},
  ]};
  const card = new T.PsTariffCard();
  card._hass = {config: {currency: 'AUD', time_zone: 'UTC'},
    states: {tariff: {state: 'peak', attributes: attrs}}};
  card._config = {entities: {tariff: 'tariff'}};
  card._render();
  const forward = card.innerHTML;
  attrs.tou_schedule = [...tou].reverse();
  card._render();
  console.log(JSON.stringify({forward, reverse: card.innerHTML}));
""")
    for html in out.values():
        assert 'Peak 2 agl reward' not in html
        assert 'Peak 2' in html
        assert 'Peak agl reward' in html
        assert html.count('agl reward') == 1
        assert '<span class="i">45.0</span><span class="e">2.0</span>' in html
        assert '<span class="i">45.4</span><span class="e">27.0</span>' in html


def test_super_export_offer_is_separate_from_base_in_tariff_and_plan():
    out = _run_board(r"""
  class FixedDate extends Date {
    constructor(...args) { super(...(args.length ? args : ['2026-11-03T06:00:00Z'])); }
    static now() { return new FixedDate().getTime(); }
  }
  context.Date = FixedDate;
  const s = (state, attributes = {}) => ({ state: String(state), attributes });
  const bonus = { window_start: '18:00', window_end: '21:00', total_rate: 0.15,
    cap_kwh: 15, remaining_kwh: null };
  const hass = { config: { time_zone: 'Australia/Sydney', currency: 'AUD' }, states: {
    earnings: s('unknown', { currency: 'AUD', export_bonus: bonus, export_bonus_coverage: 'partial' }),
    tariff: s('peak', { schedule: [{time: '00:00', buy: 0.572, sell: 0.05}] }),
    price: s(0.05, {currency: 'AUD', unit_of_measurement: 'AUD/kWh'}),
  }};
  const entities = {tariff: 'tariff', exportEarnings: 'earnings', exportPrice: 'price'};
  const ts = ['2026-11-03T06:00:00Z', '2026-11-03T07:00:00Z', '2026-11-03T08:00:00Z',
    '2026-11-03T09:00:00Z', '2026-11-03T10:00:00Z'];
  const data = {schedule: {timestamps: ts, import_price: ts.map(() => 0.572),
    export_price: ts.map(() => 0.05), export_value_price: [0.05, 0.15, 0.15, 0.10, 0.05]}};
  T.psApiCache.set('power_sync/optimization', {data});
  const plan = new T.PsPlanCard();
  plan._hass = hass; plan._config = {entities}; plan._loadHistory = () => {};
  plan.querySelector = () => ({addEventListener() {}});
  plan._render();
  const model = plan._model;
  const values = model.plan.map(r => [model.exp(r.h), model.exportValue(r.h)]);
  const tariff = new T.PsTariffCard(); tariff._hass = hass; tariff._config = {entities};
  tariff._render();
  const partial = tariff.innerHTML;
  bonus.remaining_kwh = 0;
  tariff._render();
  const exhausted = tariff.innerHTML;
  bonus.total_rate = 0.30; bonus.cap_kwh = 7;
  tariff._render();
  const custom = tariff.innerHTML;
  hass.states.earnings.attributes.export_bonus = null;
  tariff._render();
  console.log(JSON.stringify({values, plan: plan.innerHTML, partial, exhausted, custom,
    disabled: tariff.innerHTML}));
""")
    assert out["values"] == [[5, 5], [5, 15], [5, 15], [5, 10], [5, 5]]
    for html in (out["plan"], out["partial"], out["exhausted"]):
        assert "Super Export offer" in html
        assert "15.0 c/kWh total" in html
        assert "18:00–21:00" in html
        assert "first 15.0 kWh/day" in html
        assert "solar and battery" in html
        assert "base" in html
    assert 'class="e">5.0</span>' in out["partial"]
    assert "30.0 c/kWh total" in out["custom"] and "first 7.0 kWh/day" in out["custom"]
    assert "Super Export offer" not in out["disabled"]


def test_super_export_offer_validation_and_forecast_fallback():
    out = _run_board(r"""
  const bonus = {window_start: '23:00', window_end: '02:00', total_rate: 0.15, cap_kwh: 15};
  const hass = {config: {currency: 'AUD', time_zone: 'Australia/Sydney'}, states: {
    earnings: {attributes: {currency: 'AUD', export_bonus: bonus}},
  }};
  const en = {exportEarnings: 'earnings'};
  const valid = overrides => {
    hass.states.earnings.attributes.export_bonus = {...bonus, ...overrides};
    return !!T.psExportOffer(hass, en);
  };
  const result = {
    overnight: valid({}), zero: valid({cap_kwh: 0}), missing: valid({cap_kwh: null}),
    invalid: valid({window_start: '25:00'}), invalidRate: valid({total_rate: '0.15'}),
  };
  hass.config.currency = 'USD'; result.currency = valid({});
  const plan = new T.PsPlanCard(); plan._hass = hass; plan._config = {entities: en};
  const start = Date.now() + 3600000;
  const ts = Array.from({length: 4}, (_, i) => new Date(start + i * 1800000).toISOString());
  const data = {schedule: {timestamps: ts, export_price: [0.05, 0.20, 0.05, 0.05],
    export_value_price: [null, 0.15, 'invalid', 0.05]}};
  const m = plan._buildModel(data);
  result.rates = m.plan.map(r => m.exportValue(r.h));
  result.past = m.exportValue(m.nowH - 1);
  // An isolated premium at xx:05 must set the scale even when the quarter-hour
  // samples fall before and after it. Keep the fixture independent of wall time.
  const edge = Math.floor(Date.now() / 3600000) * 3600000 + 7200000;
  const short = plan._buildModel({schedule: {
    timestamps: [0, 5, 10, 15].map(min => new Date(edge + min * 60000).toISOString()),
    export_price: [0.05, 0.05, 0.05, 0.05], export_value_price: [0.05, 0.80, 0.05, 0.05],
  }});
  result.shortPremiumFits = short.pMax >= 80;
  console.log(JSON.stringify(result));
""")
    assert out == dict(overnight=True, zero=False, missing=False, invalid=False,
                       invalidRate=False, currency=False, rates=[5, 20, 5, 5], past=None,
                       shortPremiumFits=True)


def test_plan_draws_exact_partial_quota_intervals_and_scrubs_their_value():
    out = _run_board(r"""
  class El {
    constructor(tag = '') { this.tag = tag; this.children = []; this.attrs = {}; this.style = {}; }
    appendChild(el) { this.children.push(el); }
    setAttribute(k, v) { this.attrs[k] = v; }
    set textContent(v) { this.text = v; this.children = []; }
    get textContent() { return this.text || ''; }
  }
  context.document.createElementNS = (_, tag) => new El(tag);
  const start = Date.now() + 3600000;
  const ts = Array.from({length: 4}, (_, i) => new Date(start + i * 300000).toISOString());
  const data = {schedule: {timestamps: ts, export_price: [0.05, 0.05, 0.05, 0.05],
    export_value_price: [0.15, 0.10, 0.05, 0.05]}};
  const card = new T.PsPlanCard(); card._hass = {config: {currency: 'AUD'}};
  card._api = () => data;
  const svg = new El('svg'); svg.clientWidth = 480; svg.clientHeight = 320;
  const tip = new El();
  card.querySelector = s => s === 'svg.dayline' ? svg : s === '[data-sc="v"]' ? tip : null;
  const m = card._model = card._buildModel(data);
  card._draw();
  const value = svg.children.find(e => e.tag === 'path' && e.attrs['stroke-dasharray'] === '2 3');
  const x = card._geo.x, y = card._geo.yP;
  card._setScrub(m.plan[1].h + 0.001);
  console.log(JSON.stringify({path: value?.attrs.d, expected:
    `M${x(m.plan[0].h)},${y(15)} L${x(m.plan[0].h + 5/60)},${y(15)} ` +
    `L${x(m.plan[1].h)},${y(10)} L${x(m.plan[1].h + 5/60)},${y(10)} `,
    tip: tip.textContent}));
""")
    assert out["path"] == out["expected"]
    assert out["tip"] == "10.0 c"


def test_now_export_rate_uses_eligible_total_bonus_then_returns_to_base():
    """Ticket 446: the current rate must agree with capped export earnings."""
    out = _run_board(r"""
  const now = Date.parse('2026-11-02T08:21:00Z'); // 19:21 Sydney, browser is UTC
  vm.runInContext(`Date.now = () => ${now}`, context);
  const bonus = { day: '2026-11-02', window_start: '18:00', window_end: '21:00',
    total_rate: 0.15, remaining_kwh: 10, observed_at: '2026-11-02T08:21:00+00:00' };
  const s = (state, attributes = {}) => ({ state: String(state), attributes });
  const states = { grid: s(-5.2, { unit_of_measurement: 'kW' }),
    price: s(0.05, { unit_of_measurement: 'AUD/kWh', currency: 'AUD' }),
    earnings: s(0.75, { currency: 'AUD', coverage: 'complete', export_bonus_coverage: 'complete', export_bonus: bonus }) };
  const card = new T.PsNowCard();
  card._hass = { states, config: { currency: 'AUD', time_zone: 'Australia/Sydney' } };
  card._config = { entities: { grid: 'grid', exportPrice: 'price', exportEarnings: 'earnings' } };
  card._api = () => ({ enabled: true, daily_cost_breakdown: { zerohero: {
    status: 'enabled', window_start: '18:00', window_end: '21:00', super_export_rate: 0.15,
    bonus_export_cap_kwh: 15, bonus_export_kwh_remaining: 10 } } });
  const render = () => { card._render(); return card.innerHTML; };
  const active = render();
  bonus.remaining_kwh = 0;
  const exhausted = render();
  bonus.remaining_kwh = 10;
  vm.runInContext(`Date.now = () => ${Date.parse('2026-11-02T10:00:00Z')}`, context);
  const ended = render();
  console.log(JSON.stringify({ active, exhausted, ended }));
""")
    assert "Exporting at 15.0 c/kWh" in out["active"]
    assert "Exporting at 5.0 c/kWh" in out["exhausted"]
    assert "Exporting at 5.0 c/kWh" in out["ended"]


def test_now_bonus_rate_guards_local_window_quota_coverage_currency_and_staleness():
    out = _run_board(r"""
  const render = (options = {}) => {
    const now = Date.parse(options.now || '2026-11-02T08:21:00Z');
    vm.runInContext(`Date.now = () => ${now}`, context);
    const bonus = { day: '2026-11-02', window_start: '18:00', window_end: '21:00',
      total_rate: 0.15, remaining_kwh: 5, observed_at: new Date(now).toISOString(), ...options.bonus };
    const attrs = { currency: 'AUD', coverage: 'complete', export_bonus_coverage: 'complete', export_bonus: bonus, ...options.attrs };
    const card = new T.PsNowCard();
    card._hass = { config: { currency: options.currency || 'AUD', time_zone: options.zone === undefined ? 'Australia/Sydney' : options.zone }, states: {
      grid: { state: options.grid || '-5.2', attributes: { unit_of_measurement: 'kW' } },
      price: { state: options.price || '0.05', attributes: { currency: 'AUD', unit_of_measurement: options.priceUnit || 'AUD/kWh', ...options.priceAttrs } },
      earnings: { state: options.earningsState || '0.75', attributes: attrs },
    } };
    card._config = { entities: { grid: 'grid', exportPrice: 'price', exportEarnings: 'earnings' } };
    card._api = () => null; card._render(); return card.innerHTML;
  };
  console.log(JSON.stringify({
    partial: render({ attrs: { export_bonus_coverage: 'partial' } }),
    hardwareGap: render({ attrs: { coverage: 'partial' } }),
    unknown: render({ bonus: { remaining_kwh: null } }),
    missing: render({ bonus: { remaining_kwh: '' } }),
    stale: render({ bonus: { observed_at: '2026-11-02T08:15:00Z' } }),
    oldDay: render({ bonus: { day: '2026-11-01' } }),
    noZone: render({ zone: '' }), badZone: render({ zone: 'Bad/Timezone' }),
    currencyMismatch: render({ attrs: { currency: 'GBP' } }),
    noPrice: render({ price: 'unavailable' }),
    offline: render({ earningsState: 'unavailable' }),
    before: render({ now: '2026-11-02T06:59:00Z' }),
    start: render({ now: '2026-11-02T07:00:00Z' }),
    ended: render({ now: '2026-11-02T10:00:00Z' }),
    winter: render({ now: '2026-07-02T08:00:00Z', bonus: { day: '2026-07-02' } }),
    overnight: render({ now: '2026-11-01T14:00:00Z', bonus: { window_start: '23:00', window_end: '02:00' } }),
    outsideOvernight: render({ bonus: { window_start: '23:00', window_end: '02:00' } }),
    custom: render({ bonus: { total_rate: 0.1075, remaining_kwh: 0.001 } }),
    higherBase: render({ price: '0.20' }),
    minorBase: render({ price: '5', priceUnit: 'c/kWh' }),
    haCurrencyDiffers: render({ currency: 'GBP' }),
    gbp: render({ priceUnit: 'GBP/kWh', priceAttrs: { currency: 'GBP' }, attrs: { currency: 'GBP' } }),
    baseProvider: render({ attrs: { export_bonus: null } }),
    importing: render({ grid: '5.2' }),
    idle: render({ grid: '0.01' }),
  }));
""")
    for key in ("partial", "hardwareGap", "unknown", "missing", "stale", "oldDay",
                "noZone", "badZone", "currencyMismatch", "offline"):
        assert "Exporting at 5.0" in out[key], key
        assert "base rate; bonus unknown" in out[key], key
    assert "15.0" not in out["noPrice"]
    assert "Exporting (rate unknown)" in out["noPrice"]
    for key in ("before", "ended", "outsideOvernight", "baseProvider"):
        assert "Exporting at 5.0 c/kWh" in out[key], key
        assert "bonus unknown" not in out[key], key
    for key in ("start", "winter", "overnight", "minorBase", "haCurrencyDiffers"):
        assert "Exporting at 15.0 c/kWh" in out[key], key
    assert "Exporting at 10.8 c/kWh" in out["custom"]
    assert "Exporting at 20.0 c/kWh" in out["higherBase"]
    assert "Exporting at 15.0 p/kWh" in out["gbp"]
    assert "Exporting" not in out["importing"]
    assert "Exporting" not in out["idle"]


def test_plan_missing_source_and_value_arrays_keep_legacy_meaning():
    out = _run_board(r"""
  const t = Date.now();
  const base = { timestamps: [new Date(t).toISOString()], charge_w: [4000], export_price: [0.1] };
  const cases = [undefined, [null], [''], ['bad'], [0], [2000], [25]];
  const rows = cases.map(grid_import_w => T.psSchedule({ schedule: { ...base, grid_import_w } }).rows[0]);
  console.log(JSON.stringify({ acts: rows.map(r => r.act), values: rows.map(r => r.exportValuePrice) }));
""")
    assert out["acts"] == ["charge", "charge", "charge", "charge", "solar", "charge", "charge"]
    assert out["values"] == [10] * 7


def test_plan_strip_labels_slots_by_planned_command():
    """A full battery under self-consumption moves ~0 W but is not a hold."""
    out = _run_board(r"""
  const t = Date.now();
  const ts = [0, 1, 2, 3, 4, 5, 6].map(i => new Date(t + i * 300000).toISOString());
  const schedule = {
    timestamps: ts,
    action: ['self_consumption', 'self_consumption', 'idle', 'charge', 'charge', 'export', 'discharge'],
    charge_w: [0, 3000, 0, 5000, 4000, 0, 0],
    discharge_w: [0, 0, 0, 0, 0, 5000, 5000],
    battery_consume_w: [0, 0, 0, 0, 0, 0, 0],
    battery_export_w: [0, 0, 0, 0, 0, 5000, 5000],
    grid_import_w: [0, 0, 0, 5000, 0, 0, 0],
  };
  const withActions = T.psSchedule({ schedule }).rows.map(r => r.act);
  const { action, ...legacy } = schedule;
  const withoutActions = T.psSchedule({ schedule: legacy }).rows.map(r => r.act);
  console.log(JSON.stringify({ withActions, withoutActions }));
""")
    assert out["withActions"] == [
        "self", "solar", "hold", "charge", "solar", "export", "export",
    ]
    # Older backends without the action array keep the power-based labels.
    assert out["withoutActions"] == [
        "hold", "solar", "hold", "charge", "solar", "export", "export",
    ]


def test_solar_windows_do_not_merge_across_grid_charging():
    out = _run_board(r"""
  const rows = [0, 1, 2].map(i => ({ t: i * 1800000, act: i === 1 ? 'charge' : 'solar' }));
  console.log(JSON.stringify({ windows: T.psWindows(rows, 30, 'solar', 0).map(w => [w.start, w.end]) }));
""")
    assert out["windows"] == [[0, 1800000], [3600000, 5400000]]


def test_plan_exhausted_bonus_and_partial_interval_keep_total_export():
    out = _run_board(r"""
  const fixed = Date.parse('2026-10-31T18:15:00Z');
  context.Date = class extends Date {
    constructor(...args) { super(...(args.length ? args : [fixed])); }
    static now() { return fixed; }
  };
  const data = {
    daily_cost_breakdown: { zerohero: { status: 'enabled', bonus_export_cap_kwh: 15, bonus_export_kwh_remaining: 0 } },
    schedule: {
      timestamps: ['2026-10-31T18:00:00Z', '2026-10-31T18:30:00Z'],
      charge_w: [0, 0], discharge_w: [10000, 0], battery_consume_w: [0, 0], battery_export_w: [10000, 0],
      export_price: [0.02, 0.02], export_value_price: [0.02, null],
    },
  };
  const card = new T.PsPlanCard();
  card._hass = { states: {}, locale: { time_format: '24' }, config: { currency: 'AUD' } };
  card._config = { entities: {} }; card._api = () => data; card._loadHistory = () => {};
  card.querySelector = () => ({ addEventListener() {} });
  card._render(); const enabled = card.innerHTML;
  data.daily_cost_breakdown.zerohero.status = 'disabled';
  card._render(); const disabled = card.innerHTML;
  data.daily_cost_breakdown.zerohero = { status: 'enabled', bonus_export_cap_kwh: 0, bonus_export_kwh_remaining: 0 };
  card._render();
  console.log(JSON.stringify({ enabled, disabled, zero: card.innerHTML }));
""")
    assert "2.5 kWh" in out["enabled"] and "A$0.05" in out["enabled"]
    assert "0.0 kWh remaining today" in out["enabled"]
    assert "Super Export bonus cap" not in out["disabled"]
    assert "Super Export bonus cap" in out["zero"] and "0.0 kWh/day" in out["zero"]


def test_cached_api_payload_does_not_re_render_forever():
    """A resolved cache hit must not invalidate the card (render -> _api loop)."""
    out = _run_board(r"""
  let apiCalls = 0, renders = 0;
  const hass = {
    states: {}, locale: {}, config: {},
    callApi: async () => { apiCalls += 1; return { predicted_savings: 3 }; },
  };
  const card = new T.PsTodayCard();
  Object.defineProperty(card, 'isConnected', { value: true });
  const original = card._render.bind(card);
  card._render = () => { renders += 1; original(); };
  card.config = { entities: {} };
  card.hass = hass;
  setTimeout(() => {
    card.hass = { ...hass };
    setTimeout(() => console.log(JSON.stringify({ apiCalls, renders })), 50);
  }, 50);
""")
    assert out["apiCalls"] == 1
    # First render, one more when the payload lands; then nothing new.
    assert out["renders"] <= 3


def test_saved_custom_selection_initializes_shared_charge_discharge_duration():
    """Live installs keep the custom number at its minimum (1 minute); it must
    not replace the chosen duration unless the discharge select is Custom."""
    out = _run_board(r"""
  const calls = [];
  const st = (state, attributes = {}) => ({ state, attributes, last_updated: 'x' });
  const makeHass = (selectState, customValue) => ({
    states: {
      'sensor.power_sync_battery_mode': st('normal'),
      'select.power_sync_force_charge_duration': st('30', { options: ['5', '15', '30', '60'] }),
      'select.power_sync_force_discharge_duration': st(selectState, { options: ['5', '15', '30', 'Custom'] }),
      'number.power_sync_force_discharge_custom_duration': st(String(customValue), { min: 1, max: 1440, step: 1 }),
    },
    locale: {}, config: {},
    callApi: async () => null,
    callService: async (domain, service, data) => { calls.push([service, data]); },
  });
  const press = (card, kind) => {
    const evt = { target: { closest: sel => (sel === 'button[data-kind]' ? { dataset: { kind } } : null) } };
    card._onClick(evt); card._onClick(evt);
  };
  const entities = {
    mode: 'sensor.power_sync_battery_mode',
    chargeDuration: 'select.power_sync_force_charge_duration',
    dischargeDuration: 'select.power_sync_force_discharge_duration',
    customDischarge: 'number.power_sync_force_discharge_custom_duration',
  };
  const card = new T.PsControlsCard();
  card.config = { entities };
  card.hass = makeHass('5', 1);
  card._duration = 30;
  press(card, 'discharge');
  const customCard = new T.PsControlsCard();
  customCard.config = { entities };
  customCard.hass = makeHass('Custom', 90);
  press(customCard, 'discharge');
  press(customCard, 'charge');
  setTimeout(() => console.log(JSON.stringify({ calls })), 20);
""")
    assert out["calls"] == [
        ["force_discharge", {"duration": "30"}],
        ["force_discharge", {"duration": "90"}],
        ["force_charge", {"duration": "90"}],
    ]



def test_chart_sampling_respects_steps_gaps_and_negative_values():
    out = _run_board(r"""
  const pts = [[1, -2], [2, 0], [3, 4], [4, NaN]];
  const sample = (step, at) => T.psChartValue({ pts, step }, at);
  console.log(JSON.stringify({
    before: sample(true, 0), after: sample(false, 4),
    step: sample(true, 1.5), line: sample(false, 1.5),
    boundary: sample(true, 2), last: sample(true, 3),
    empty: T.psChartValue({ pts: [] }, 0),
  }));
""")
    assert out == dict(before=None, after=None, step=-2, line=-1,
                       boundary=0, last=4, empty=None)


def test_forecast_cards_show_greedy_inputs_without_claiming_planned_generation():
    out = _run_board(r"""
  const ts = [new Date(Date.now() + 300000).toISOString()];
  T.psApiCache.set('power_sync/optimization', { data: {
    forecast_series: { timestamps: ts, interval_minutes: 5,
      solar_forecast_values_kw: [4], load_forecast_values_kw: [2] },
  }});
  const card = new T.PsSolarLoadCard();
  card._hass = { states: {
    'sensor.rest': { state: '18.6', attributes: { unit_of_measurement: 'kWh' } },
    'sensor.tomorrow': { state: '20.4', attributes: { unit_of_measurement: 'kWh' } },
    'switch.away': { state: 'on', attributes: {} },
  } };
  card._config = { entities: { todayRemaining: 'sensor.rest', tomorrow: 'sensor.tomorrow', away: 'switch.away' } };
  card._render();
  const merged = card.innerHTML;
  const bare = new T.PsSolarLoadCard();
  bare._hass = { states: {} }; bare._config = { entities: {} }; bare._render();
  T.psApiCache.delete('power_sync/optimization');
  const waiting = new T.PsSolarLoadCard();
  waiting._hass = card._hass; waiting._config = card._config; waiting._render();
  console.log(JSON.stringify({ merged, bare: bare.innerHTML, waiting: waiting.innerHTML }));
""")
    # One card carries the 48-hour chart and the load forecast totals.
    merged = out["merged"]
    assert 'aria-label="Solar and load forecast for 48 hours"' in merged
    assert "Home, rest of today" in merged and "18.6<small>kWh" in merged
    assert "Home, tomorrow" in merged and "20.4<small>kWh" in merged
    assert "Peak home load" in merged and "2.0<small>kW" in merged
    assert "Solar, next 24 h" in merged and "0.3<small>kWh" in merged
    assert "Away mode is on" in merged
    assert "Home, rest of today" not in out["bare"]
    assert "Solar, next 24 h" in out["bare"]
    # Load totals still show while the optimiser forecast is pending.
    assert "18.6<small>kWh" in out["waiting"]
    assert "Waiting for the next forecast." in out["waiting"]
    assert "<svg" not in out["waiting"]


def test_battery_plan_labels_fit_without_overlapping_near_midnight():
    """#213: a valid midnight boundary must not overprint the start time."""
    out = _run_board(r"""
  class El {
    constructor(tag = '') {
      this.tag = tag; this.children = []; this.style = {}; this.attrs = {};
      this.clientHeight = 180;
      this.classList = { contains: name => this.className === name };
    }
    appendChild(el) { this.children.push(el); el.parentElement = this; }
    insertBefore(el) { this.appendChild(el); }
    remove() { this.parentElement.children = this.parentElement.children.filter(el => el !== this); }
    setAttribute(k, v) { this.attrs[k] = v; }
    querySelector(sel) { return this.children.find(e => '.' + e.className === sel); }
    getComputedTextLength() { return this.textContent.length * 6.3; }
    set textContent(value) { this._text = value; this.children = []; }
    get textContent() { return this._text || ''; }
  }
  context.document.createElement = tag => new El(tag);
  context.document.createElementNS = (_, tag) => new El(tag);
  const results = [];
  for (const width of [180, 320, 480]) {
    for (const format of ['12', '24']) {
      for (const minute of [0, 30, 45]) {
        class ChartDate extends Date {
          constructor(...args) { super(...(args.length ? args : [2026, 10, 2, 23, minute])); }
          static now() { return new ChartDate().getTime(); }
        }
        context.Date = ChartDate;
        const start = ChartDate.now();
        const ts = Array.from({length: 192}, (_, i) => new Date(start + i * 900000).toISOString());
        T.psApiCache.set('power_sync/optimization', { data: {schedule: {
          timestamps: ts, charge_w: ts.map(() => 3000), discharge_w: ts.map(() => 0),
        }}});
        const card = new T.PsBatteryPlanCard();
        card._hass = {locale: {language: 'en-US', time_format: format}};
        const svg = new El('svg'), parent = new El();
        svg.clientWidth = width; parent.appendChild(svg);
        card.querySelector = () => svg;
        card._draw();
        const labels = svg.children.filter(el => el.tag === 'text' && el.attrs.y === 176);
        const boxes = labels.map(el => {
          const w = el.getComputedTextLength(), anchor = el.attrs['text-anchor'];
          const left = Number(el.attrs.x) - (anchor === 'middle' ? w / 2 : anchor === 'end' ? w : 0);
          return {left, right: left + w, text: el.textContent};
        });
        let previous = null;
        const fits = boxes.every(b => {
          const valid = b.left >= 34 && b.right <= width - 10 && (!previous || b.left - previous.right >= 8);
          previous = b; return valid;
        });
        // Sparse axis labels must not remove the exact timestamp from tooltips.
        svg.onkeydown({key: 'ArrowRight', preventDefault() {}});
        const tip = svg.parentElement.querySelector('.graph-tooltip');
        results.push({width, format, minute, fits, count: boxes.length, boxes,
          tooltip: !tip.hidden && tip.innerHTML.includes('3.00 kW')});
        svg.clientWidth = width + 120;
        card._draw();
        results[results.length - 1].bars = svg.children.filter(el => el.tag === 'rect').length;
      }
    }
  }
  console.log(JSON.stringify({results}));
""")
    for sample in out["results"]:
        assert sample["fits"], sample
        assert sample["count"] >= (2 if sample["width"] >= 320 else 1), sample
        assert sample["tooltip"], sample
        assert sample["bars"] == 192, sample


def test_battery_plan_covers_48_hours_of_a_5_minute_plan():
    """A 5-minute LP plan must still chart the full 48 h, not the first 192 rows (16 h)."""
    out = _run_board(r"""
  class El {
    constructor(tag = '') {
      this.tag = tag; this.children = []; this.style = {}; this.attrs = {};
      this.clientWidth = 480; this.clientHeight = 180;
      this.classList = { contains: name => this.className === name };
    }
    appendChild(el) { this.children.push(el); el.parentElement = this; }
    insertBefore(el) { this.appendChild(el); }
    remove() { this.parentElement.children = this.parentElement.children.filter(el => el !== this); }
    setAttribute(k, v) { this.attrs[k] = v; }
    querySelector(sel) { return this.children.find(e => '.' + e.className === sel); }
    getComputedTextLength() { return this.textContent.length * 6.3; }
    set textContent(value) { this._text = value; this.children = []; }
    get textContent() { return this._text || ''; }
  }
  context.document.createElement = tag => new El(tag);
  context.document.createElementNS = (_, tag) => new El(tag);
  class ChartDate extends Date {
    constructor(...args) { super(...(args.length ? args : [2026, 10, 2, 6, 0])); }
    static now() { return new ChartDate().getTime(); }
  }
  context.Date = ChartDate;
  const start = ChartDate.now();
  // 48 h at 5-minute resolution; only the final 6 h discharge.
  const ts = Array.from({length: 576}, (_, i) => new Date(start + i * 300000).toISOString());
  T.psApiCache.set('power_sync/optimization', { data: {schedule: {
    timestamps: ts,
    charge_w: ts.map((_, i) => (i < 504 ? 3000 : 0)),
    discharge_w: ts.map((_, i) => (i < 504 ? 0 : 2000)),
  }}});
  const card = new T.PsBatteryPlanCard();
  card._hass = {locale: {language: 'en-US', time_format: '24'}};
  const svg = new El('svg'), parent = new El();
  parent.appendChild(svg);
  card.querySelector = () => svg;
  card._draw();
  const rects = svg.children.filter(el => el.tag === 'rect');
  // Discharge bars sit below the zero line, so they start where charge bars end.
  const zero = Number(rects[0].attrs.y) + Number(rects[0].attrs.height);
  const neg = rects.filter(el => Math.abs(Number(el.attrs.y) - zero) < 0.01);
  console.log(JSON.stringify({bars: rects.length, discharging: neg.length}));
""")
    assert out["bars"] == 192, out
    # The last 6 h (24 x 15-minute bars) are discharging and must be visible.
    assert out["discharging"] == 24, out


def test_every_small_chart_has_working_pointer_and_keyboard_tooltips():
    out = _run_board(r"""
  class El {
    constructor() {
      this.children = []; this.style = {}; this.attrs = {};
      this.clientWidth = 320; this.clientHeight = 180; this.offsetWidth = 180;
      this.classList = { contains: name => this.className === name };
    }
    appendChild(el) { this.children.push(el); el.parentElement = this; }
    insertBefore(el) { this.appendChild(el); }
    remove() { this.parentElement.children = this.parentElement.children.filter(el => el !== this); }
    setAttribute(k, v) { this.attrs[k] = v; }
    querySelector(sel) { return this.children.find(e => '.' + e.className === sel); }
    getBoundingClientRect() { return { left: 100, width: 640 }; }
  }
  context.document.createElement = () => new El();
  context.document.createElementNS = () => new El();
  // Use local evening in every timezone: the noon pointer must have history.
  class ChartDate extends Date {
    constructor(...args) { super(...(args.length ? args : [2026, 9, 30, 18, 0])); }
    static now() { return new ChartDate().getTime(); }
  }
  context.Date = ChartDate;
  const now = new ChartDate();
  const ts = Array.from({length: 97}, (_, i) => new Date(now.getTime() + i * 1800000).toISOString());
  T.psApiCache.set('power_sync/optimization', { data: {
    last_optimization: 'test', schedule: { timestamps: ts, charge_w: [3000, 0, 0], discharge_w: [0, 2000, 0] },
    forecast_series: { timestamps: ts, load_forecast_values_kw: ts.map(() => 2), planned_forecast_values_kw: ts.map(() => 0) },
  }});
  const results = {};
  for (const name of ['PsPricesCard', 'PsEnergyCard', 'PsSolarLoadCard', 'PsBatteryPlanCard']) {
    const card = new T[name]();
    card._hass = { states: { 'sensor.x': { state: '1', attributes: { unit_of_measurement: 'kW' } } } };
    card._config = { entities: { importPrice: 'sensor.x', exportPrice: 'sensor.x', home: 'sensor.x', battery: 'sensor.x' } };
    card._hist = { 'sensor.x': [[new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime(), 1], [now.getTime(), 2]] };
    const svg = new El(), parent = new El(); parent.appendChild(svg);
    card.querySelector = () => svg;
    card._draw();
    const tip = svg.parentElement.querySelector('.graph-tooltip');
    const move = svg.onpointermove;
    // A scaled viewport must use the same chart coordinate as the plot.
    move({ clientX: 100 + 2 * 172 });
    const pointer = !tip.hidden && /kW|kWh/.test(tip.innerHTML) && !/undefined|NaN/.test(tip.innerHTML);
    svg.onpointerleave(); const leave = tip.hidden;
    svg.onkeydown({ key: 'ArrowRight', preventDefault() {} });
    const keyboard = !tip.hidden;
    svg.onkeydown({ key: 'Escape' }); const escape = tip.hidden;
    svg.onpointerdown({ clientX: 100 + 2 * 172 }); const tap = !tip.hidden;
    svg.onblur(); const blur = tip.hidden;
    // Repeated resize redraws retain one wrapper/tooltip and replace handlers.
    card._draw(); card._draw();
    const oneTip = svg.parentElement.children.filter(e => e.className === 'graph-tooltip').length === 1;
    svg.onpointermove({ clientX: 100 }); const outside = tip.hidden;
    results[name] = { pointer, leave, keyboard, escape, tap, blur, oneTip, outside, focusable: svg.attrs.tabindex === '0' };
  }
  // Negative and zero bars keep direction and real magnitude; empty data hides.
  const svg = new El(), parent = new El(); parent.appendChild(svg);
  T.psBars(svg, { vals: [-2, 0], y0: -3, y1: 3, times: ['first', 'second'] });
  svg.onpointerdown({ clientX: 100 + 2 * 60 });
  const tip = svg.parentElement.querySelector('.graph-tooltip');
  results.negativeBar = /Discharging/.test(tip.innerHTML) && /2.00 kW/.test(tip.innerHTML);
  T.psBars(svg, { vals: [], y0: -3, y1: 3 });
  svg.onpointerdown({ clientX: 100 + 2 * 60 });
  results.empty = tip.hidden;
  console.log(JSON.stringify(results));
""")
    assert out.pop('negativeBar') is True
    assert out.pop('empty') is True
    for card, checks in out.items():
        assert all(checks.values()), (card, checks)


def test_plan_current_control_follows_live_command_while_api_is_cached():
    """An accepted force command must not retain the cached self-consumption chip."""
    out = _run_board(r"""
  const now = Date.now(), step = 300000;
  const ts = [0, 1, 2].map(i => new Date(now - step + i * step).toISOString());
  const data = {enabled: true, current_action: 'self_consumption',
    effective_current_action: 'self_consumption', schedule: {
      timestamps: ts, soc: [0.8, 0.79, 0.78], charge_w: [0, 0, 0],
      discharge_w: [5000, 5000, 5000], battery_export_w: [5000, 5000, 5000],
      battery_consume_w: [0, 0, 0], import_price: [0.4, 0.4, 0.4], export_price: [0.1, 0.1, 0.1],
  }};
  const card = new T.PsPlanCard();
  card._config = {entities: {mode: 'sensor.mode'}};
  card._api = () => data;
  card._loadHistory = () => {};
  card.querySelector = () => ({addEventListener() {}});
  const samples = [];
  for (const mode of ['force_discharge', 'force_charge', 'hold_soc', 'self_consumption', 'normal', 'unavailable']) {
    for (const status of ['accepted', 'pending', 'restore_pending']) {
      card._hass = {states: {'sensor.mode': {state: mode, attributes: {
        control_source: 'optimizer', command_status: status, remaining_minutes: 138,
      }}}, config: {}, locale: {}};
      card._render();
      samples.push({mode, status, chip: card.innerHTML.match(/<span>Current control<\/span><b>(.*?)<\/b>/)?.[1]});
    }
  }
  console.log(JSON.stringify({samples}));
""")
    for sample in out["samples"]:
        mode, status, chip = sample["mode"], sample["status"], sample["chip"]
        if mode in ("normal", "unavailable"):
            assert chip == "Self-consumption"
        elif status == "restore_pending":
            assert chip == "Restoring…"
        elif status == "pending":
            assert chip == "Waiting for command acknowledgement"
        else:
            request = {"force_discharge": "Discharge", "force_charge": "Charge",
                       "hold_soc": "Battery hold", "self_consumption": "Self-consumption"}[mode]
            assert chip == f"{request} requested by the optimiser. 2 h 18 min left."


def test_plan_refreshes_effective_action_without_a_new_solve():
    out = _run_board(r"""
  const card = new T.PsPlanCard();
  card._config = {entities: {}};
  card._hass = {states: {}, config: {}, locale: {}};
  const data = {last_optimization: '2026-11-17T07:50:00Z', current_action: 'self_consumption', effective_current_action: 'self_consumption'};
  T.psApiCache.set('power_sync/optimization', {at: Date.now(), data, promise: null});
  const before = card._signature();
  data.effective_current_action = 'discharge';
  const after = card._signature();
  console.log(JSON.stringify({changed: before !== after}));
""")
    assert out["changed"] is True


def test_battery_cards_identify_command_source_without_inferring_from_optimizer():
    out = _run_board(r"""
  const samples = [];
  for (const mode of ['force_charge', 'force_discharge']) {
    for (const source of ['optimizer', 'user', 'manual', 'automation', 'aemo_spike', 'unknown', null, 'future_controller']) {
      for (const enabled of [true, false]) {
        const attributes = {command_status: 'accepted', remaining_minutes: 129};
        if (source !== null) attributes.control_source = source;
        const hass = {states: {'sensor.mode': {state: mode, attributes}}, locale: {}, config: {}};
        const data = {enabled, monitoring_mode: false, current_action: mode === 'force_charge' ? 'charge' : 'export'};
        const cards = [new T.PsNowCard(), new T.PsControlsCard()];
        for (const card of cards) {
          card._config = {entities: {mode: 'sensor.mode'}};
          card._hass = hass;
          card._api = () => data;
          card._render();
        }
        samples.push({mode, source, enabled, now: cards[0].innerHTML, controls: cards[1].innerHTML});
      }
    }
  }
  console.log(JSON.stringify({samples}));
""")
    origins = {
        "optimizer": ("Optimiser control", "by the optimiser"),
        "user": ("Manual override", "manually"),
        "manual": ("Manual override", "manually"),
        "automation": ("Automation control", "by an automation"),
        "aemo_spike": ("Price spike control", "by the price spike automation"),
    }
    for sample in out["samples"]:
        label, attribution = origins.get(
            sample["source"], ("Battery control active", "")
        )
        request = "Charge" if sample["mode"] == "force_charge" else "Discharge"
        message = f"{request} requested{f' {attribution}' if attribution else ''}."
        for card in ("now", "controls"):
            html = sample[card]
            assert label in html, sample
            assert message in html, sample
            assert "on your command" not in html, sample
            assert ("Manual override" in html) == (
                sample["source"] in ("user", "manual")
            ), sample
        assert "2 h 9 min left." in sample["controls"]
        assert "Returns to normal in" not in sample["now"]


def test_battery_card_source_changes_refresh_without_a_mode_change():
    out = _run_board(r"""
  const samples = [];
  for (const Card of [T.PsNowCard, T.PsControlsCard]) {
    const card = new Card();
    card._config = {entities: {mode: 'sensor.mode'}};
    card._api = () => null;
    const versions = [];
    for (const [index, source] of ['optimizer', 'user', null].entries()) {
      const attributes = {remaining_minutes: 15};
      if (source !== null) attributes.control_source = source;
      card._hass = {states: {'sensor.mode': {state: 'force_discharge', attributes, last_updated: String(index)}}, locale: {}, config: {}};
      card._render();
      versions.push({signature: card._signature(), html: card.innerHTML});
    }
    samples.push(versions);
  }
  console.log(JSON.stringify({samples}));
""")
    for versions in out["samples"]:
        assert len({v["signature"] for v in versions}) == 3
        for version, label in zip(
            versions, ("Optimiser control", "Manual override", "Battery control active")
        ):
            assert label in version["html"]


def test_battery_command_sources_preserve_starting_and_restoring_feedback():
    out = _run_board(r"""
  const samples = [];
  for (const Card of [T.PsNowCard, T.PsControlsCard]) {
    for (const mode of ['force_charge', 'force_discharge']) {
      for (const source of ['optimizer', 'user', 'automation', null]) {
        for (const status of ['pending', 'restore_pending']) {
          const card = new Card();
          card._config = {entities: {mode: 'sensor.mode'}};
          card._api = () => null;
          card._hass = {states: {'sensor.mode': {state: mode, attributes: {control_source: source, command_status: status, remaining_minutes: 129}}}, locale: {}, config: {}};
          card._render();
          samples.push({mode, source, status, html: card.innerHTML});
        }
      }
    }
  }
  console.log(JSON.stringify({samples}));
""")
    labels = {
        "optimizer": "Optimiser control", "user": "Manual override",
        "automation": "Automation control", None: "Battery control active",
    }
    for sample in out["samples"]:
        html = sample["html"]
        assert labels[sample["source"]] in html
        assert "2 h 9 min" not in html
        assert "requested" not in html
        if sample["status"] == "pending":
            direction = "charge" if sample["mode"] == "force_charge" else "discharge"
            assert f"Starting {direction}…" in html
            assert "Waiting for command acknowledgement" in html
        else:
            assert "Restoring" in html


def test_controls_distinguish_starting_restoring_and_acknowledged_requests():
    out = _run_board(r"""
  const card = new T.PsControlsCard();
  card.config = {entities: {mode: 'sensor.mode'}};
  card._api = () => null;
  const samples = [];
  for (const mode of ['force_charge', 'force_discharge']) {
    for (const status of ['pending', 'accepted', 'restore_pending']) {
      card._hass = {states: {'sensor.mode': {state: mode, attributes: {command_status: status, remaining_minutes: 15}}}};
      card._render();
      samples.push({mode, status, html: card.innerHTML});
    }
  }
  console.log(JSON.stringify({samples}));
""")
    for sample in out['samples']:
        html, status = sample['html'], sample['status']
        if status == 'pending':
            direction = 'charge' if sample['mode'] == 'force_charge' else 'discharge'
            assert f'Starting {direction}…' in html
            assert '15 min left.' not in html
        elif status == 'restore_pending':
            assert 'Restoring…' in html
            assert '15 min left.' not in html
        else:
            assert '15 min left.' in html


def test_now_card_shows_pending_command_status_instead_of_active_countdown():
    out = _run_board(r"""
  const card = new T.PsNowCard();
  card._config = {entities: {mode: 'sensor.mode'}};
  card._api = () => null;
  const samples = [];
  for (const mode of ['force_charge', 'force_discharge']) {
    for (const status of ['pending', 'restore_pending']) {
      card._hass = {states: {'sensor.mode': {state: mode, attributes: {command_status: status, remaining_minutes: 15}}}, locale: {}, config: {}};
      card._render();
      samples.push({mode, status, html: card.innerHTML});
    }
  }
  console.log(JSON.stringify({samples}));
""")
    for sample in out['samples']:
        html = sample['html']
        assert 'Returns to normal in' not in html
        if sample['status'] == 'restore_pending':
            assert 'Restoring normal operation…' in html
        else:
            direction = 'charge' if sample['mode'] == 'force_charge' else 'discharge'
            assert f'Starting {direction}…' in html


def test_right_now_does_not_read_step_end_as_battery_running_out():
    """The optimizer's current_action_end_time is the end of its 5-minute step.
    "Powering the home until 21:25" read as the battery running out; the card
    must state what is happening now and when the *plan* changes."""
    out = _run_board(r"""
  const now = Date.now();
  const step = 30 * 60000;
  const t0 = Math.floor(now / step) * step;
  const n = 12;
  const ts = Array.from({ length: n }, (_, i) => new Date(t0 + i * step).toISOString());
  const self = i => (i < 6 ? 1500 : 0);
  const data = {
    enabled: true, monitoring_mode: false,
    current_action: 'self_consumption',
    current_action_end_time: new Date(now + 5 * 60000).toISOString(),
    next_action: 'self_consumption', next_action_time: new Date(now + 5 * 60000).toISOString(),
    next_actions: [
      { action: 'self_consumption', timestamp: new Date(now + 5 * 60000).toISOString() },
      { action: 'charge', timestamp: new Date(t0 + 8 * step).toISOString() },
    ],
    schedule: {
      timestamps: ts, soc: Array(n).fill(0.6),
      charge_w: ts.map((_, i) => (i >= 8 ? 3000 : 0)),
      discharge_w: ts.map((_, i) => self(i)), battery_consume_w: ts.map((_, i) => self(i)),
      battery_export_w: Array(n).fill(0), ev_charging_w: Array(n).fill(0),
      import_price: Array(n).fill(0.3), export_price: Array(n).fill(0.05),
    },
  };
  T.psApiCache.set('power_sync/optimization', { at: Date.now(), data, promise: null });
  const st = (state, attributes = {}) => ({ state: String(state), attributes, last_updated: 'x' });
  const hass = {
    states: { 'sensor.soc': st(72), 'sensor.batt': st(1.9, { unit_of_measurement: 'kW' }), 'sensor.mode': st('normal') },
    locale: { time_format: '24' }, config: {}, callApi: async () => data,
  };
  const card = new T.PsNowCard();
  card._hass = hass;
  card._config = { entities: { soc: 'sensor.soc', battery: 'sensor.batt', mode: 'sensor.mode' } };
  card._render();
  const { rows, interval } = T.psSchedule(data);
  const runEnd = T.psPlannedRunEnd(rows, interval, 'self', now);
  console.log(JSON.stringify({ html: card.innerHTML, runEndHours: (runEnd - now) / 3600000, stepEnd: data.current_action_end_time }));
""")
    html = out["html"]
    headline = html.split("<h1>")[1].split("</h1>")[0]
    assert headline == "The battery is powering the home."
    assert "The plan keeps self-consumption until" in html
    # The plan runs about 3 hours, not to the 5-minute step end.
    assert 2.4 < out["runEndHours"] <= 3.0
    # A "next" action that repeats the current one is not announced; the
    # first real change from next_actions is.
    assert "Next it will power the home" not in html
    assert "Next it will charge at" in html


def test_self_consumption_heading_follows_measured_battery_flow():
    """Self-consumption permits solar charging; it does not prove discharge."""
    out = _run_board(r"""
  const samples = [];
  const st = (state, attributes = {}) => ({state: String(state), attributes});
  for (const mode of ['normal', 'self_consumption']) {
    for (const unit of ['W', 'kW']) {
      for (const gridPower of [-1.1, 1.1, 'unavailable']) {
        for (const power of [-10000, -100, 0, 100, 1900, 'unavailable']) {
          const card = new T.PsNowCard();
          card._config = {entities: {battery: 'sensor.battery', mode: 'sensor.mode', solar: 'sensor.solar', home: 'sensor.home', grid: 'sensor.grid'}};
          card._hass = {states: {
            'sensor.battery': st(typeof power === 'number' && unit === 'kW' ? power / 1000 : power, {unit_of_measurement: unit}),
            'sensor.mode': st(mode),
            'sensor.solar': st(11.5, {unit_of_measurement: 'kW'}),
            'sensor.home': st(0.4, {unit_of_measurement: 'kW'}),
            'sensor.grid': st(gridPower, {unit_of_measurement: 'kW'}),
          }, locale: {}, config: {}};
          card._api = () => ({enabled: true, current_action: 'self_consumption'});
          card._render();
          samples.push({mode, power, unit, gridPower, headline: card.innerHTML.split('<h1>')[1].split('</h1>')[0]});
        }
      }
    }
  }
  console.log(JSON.stringify({samples}));
""")
    for sample in out["samples"]:
        power = sample["power"]
        expected = (
            "Self-consumption is enabled." if power == "unavailable" else
            "The battery is charging." if power < -100 else
            "The battery is discharging and the site is exporting."
            if power > 100 and sample["gridPower"] == -1.1 else
            "The battery is powering the home." if power > 100 else
            "The battery is idle."
        )
        assert sample["headline"] == expected, sample


def test_planned_charge_heading_follows_measured_battery_flow():
    """A planned charge with no active battery command is only intent.
    Observed 2026-11-30 during a Tesla calibration: with the optimiser on and
    no command active, the board said "Charging from solar." while the battery
    discharged 2.5 kW and the site exported 5.2 kW. The headline must follow
    battery power and the lead must say the battery is not following the plan.
    An actual charge, and an active charge command, keep their wording."""
    out = _run_board(r"""
  const now = Date.now();
  const step = 5 * 60000;
  const t0 = Math.floor(now / step) * step;
  const ts = Array.from({ length: 12 }, (_, i) => new Date(t0 + i * step).toISOString());
  const data = {
    enabled: true, monitoring_mode: false,
    current_action: 'charge', effective_current_action: 'charge', planned_current_action: 'charge',
    schedule: {
      timestamps: ts, soc: Array(12).fill(86), battery_charge_w: Array(12).fill(5000),
      battery_discharge_w: Array(12).fill(0), grid_import_w: Array(12).fill(0), grid_export_w: Array(12).fill(0),
      battery_export_w: Array(12).fill(0), ev_charging_w: Array(12).fill(0),
      import_price: Array(12).fill(0.3), export_price: Array(12).fill(-0.012),
    },
  };
  const st = (state, attributes = {unit_of_measurement: 'kW'}) => ({state: String(state), attributes});
  const res = [];
  for (const [mode, battery, grid, solar, home] of [
    ['normal', 2.5, -5.2, 4.6, 1.9],
    ['normal', 0, -5.8, 7.8, 2.0],
    ['normal', 'unavailable', -5.8, 7.8, 2.0],
    ['normal', -3.0, 0, 5.0, 2.0],
    ['force_charge', 0, -5.8, 7.8, 2.0],
  ]) {
    const card = new T.PsNowCard();
    card._config = {weather: false, entities: {battery: 'b', solar: 's', home: 'h', grid: 'g', mode: 'm'}};
    card._hass = {config: {}, locale: {}, states: {
      b: st(battery), s: st(solar), h: st(home), g: st(grid),
      m: st(mode, mode === 'force_charge' ? {remaining_minutes: 3} : {}),
    }};
    card._api = () => data;
    card._render();
    res.push({mode, battery, html: card.innerHTML, headline: card.innerHTML.split('<h1>')[1].split('</h1>')[0]});
  }
  console.log(JSON.stringify(res));
""")
    flag = "The plan is to charge now, but the battery is not charging."
    discharging, idle, unknown, charging, commanded = out
    assert discharging["headline"] == "The battery is discharging and the site is exporting."
    assert flag in discharging["html"]
    assert "Charging" not in discharging["headline"]
    assert idle["headline"] == "The battery is idle."
    assert flag in idle["html"]
    # Without battery power the plan wording is the only information.
    assert unknown["headline"] == "Charging."
    assert flag not in unknown["html"]
    assert charging["headline"] == "Charging from solar."
    assert flag not in charging["html"]
    # An active charge command keeps its own request wording.
    assert commanded["headline"] == "Charge requested."
    assert flag not in commanded["html"]


def test_planned_export_heading_follows_measured_battery_flow():
    """Ticket #21: a planned export without an active battery command is
    only intent, like a planned charge. Observed 2026-12-02 (Sydney): with
    the optimiser on and no command active, the board said "Exporting to the
    grid." while the battery charged 4.8 kW from solar and the grid was idle,
    and again while the battery charged 0.5 kW and the site imported. The
    headline must follow the measured flow and the lead must say the battery
    is not following the plan. A real export, unknown battery power and an
    active discharge command keep their wording."""
    out = _run_board(r"""
  const now = Date.now();
  const step = 5 * 60000;
  const t0 = Math.floor(now / step) * step;
  const n = 48;
  const ts = Array.from({ length: n }, (_, i) => new Date(t0 + i * step).toISOString());
  const data = {
    enabled: true, monitoring_mode: false,
    current_action: 'export', effective_current_action: 'export', planned_current_action: 'export',
    schedule: {
      timestamps: ts, action: Array(n).fill('export'), soc: ts.map((_, i) => 88 - i), charge_w: Array(n).fill(0),
      discharge_w: Array(n).fill(9000), grid_import_w: Array(n).fill(0),
      battery_export_w: Array(n).fill(9000), battery_consume_w: Array(n).fill(0), ev_charging_w: Array(n).fill(0),
      import_price: Array(n).fill(0.54), export_price: Array(n).fill(0.28),
    },
  };
  const st = (state, attributes = {unit_of_measurement: 'kW'}) => ({state: String(state), attributes});
  const res = [];
  for (const [mode, battery, grid, solar, home] of [
    ['normal', -4.8, 0, 6.3, 1.5],
    ['normal', -0.5, 0.1, 4.3, 3.8],
    ['normal', 0, 0.6, 0, 0.6],
    ['normal', 1.0, 0.5, 0, 1.5],
    ['normal', 5.2, -9.5, 6.1, 1.8],
    ['normal', 5.2, 'unavailable', 6.1, 1.8],
    ['normal', 'unavailable', -9.5, 6.1, 1.8],
    ['force_discharge', -4.8, 0, 6.3, 1.5],
  ]) {
    const card = new T.PsNowCard();
    card._config = {weather: false, entities: {battery: 'b', solar: 's', home: 'h', grid: 'g', mode: 'm'}};
    card._hass = {config: {}, locale: {}, states: {
      b: st(battery), s: st(solar), h: st(home), g: st(grid),
      m: st(mode, mode === 'force_discharge' ? {remaining_minutes: 200, control_source: 'optimizer'} : {}),
    }};
    card._api = () => data;
    card._render();
    res.push({mode, battery, html: card.innerHTML, headline: card.innerHTML.split('<h1>')[1].split('</h1>')[0]});
  }
  console.log(JSON.stringify(res));
""")
    flag = "The plan is to export now, but the battery is not exporting."
    solar_charging, small_charge, idle, home_only, exporting, grid_unknown, unknown, commanded = out
    assert solar_charging["headline"] == "Solar is powering the home and charging the battery."
    assert flag in solar_charging["html"]
    assert "The plan keeps this going until" not in solar_charging["html"]
    assert small_charge["headline"] == "Solar is powering the home and charging the battery."
    assert flag in small_charge["html"]
    assert idle["headline"] == "The battery is idle."
    assert flag in idle["html"]
    # Discharging into the home while the site imports is not an export.
    assert home_only["headline"] == "The battery is powering the home."
    assert flag in home_only["html"]
    # A battery that is exporting keeps the plan wording and its run end.
    assert exporting["headline"] == "Exporting to the grid."
    assert flag not in exporting["html"]
    assert "The plan keeps this going until" in exporting["html"]
    # Unknown grid power leaves a discharging battery on the plan wording.
    assert grid_unknown["headline"] == "Exporting to the grid."
    assert flag not in grid_unknown["html"]
    # Without battery power the plan wording is the only information.
    assert unknown["headline"] == "Exporting to the grid."
    assert flag not in unknown["html"]
    # An active discharge command keeps its own request wording.
    assert commanded["headline"] == "Discharge requested by the optimiser."
    assert flag not in commanded["html"]


def test_optimiser_discharge_command_announces_the_next_plan_change():
    """Ticket #21: during an optimiser discharge command the API reports
    effective_current_action "discharge". The board read that as power-the-home,
    so it skipped the plan's switch to self-consumption at 8:45 PM and said
    "Next it will export at Thu 5:00 PM" (the following day's export). A
    discharge command is the export the plan rows show, so the next change is
    self-consumption, on Right now and in the plan's Next control chip.
    "no_discharge" (scheduled EV preserve) is not an export."""
    out = _run_board(r"""
  const now = Date.now();
  const step = 5 * 60000;
  const t0 = Math.floor(now / step) * step - 2 * step;
  const n = 288;
  const ts = Array.from({ length: n }, (_, i) => new Date(t0 + i * step).toISOString());
  const exportUntil = 42, exportAgain = 280;
  const act = i => (i < exportUntil || i >= exportAgain ? 'export' : 'self_consumption');
  const exp = i => (act(i) === 'export' ? 9000 : 0);
  const iso = i => new Date(t0 + i * step).toISOString();
  const data = {
    enabled: true, monitoring_mode: false,
    current_action: 'discharge', effective_current_action: 'discharge', planned_current_action: 'export',
    next_action: 'self_consumption', next_action_time: iso(exportUntil),
    next_actions: [
      { action: 'export', timestamp: iso(0) },
      { action: 'self_consumption', timestamp: iso(exportUntil) },
      { action: 'export', timestamp: iso(exportAgain) },
    ],
    schedule: {
      timestamps: ts, action: ts.map((_, i) => act(i)), soc: ts.map((_, i) => Math.max(1, 88 - i * 0.4)),
      charge_w: Array(n).fill(0), discharge_w: ts.map((_, i) => exp(i) || 800), grid_import_w: Array(n).fill(0),
      battery_export_w: ts.map((_, i) => exp(i)), battery_consume_w: ts.map((_, i) => (exp(i) ? 0 : 800)),
      ev_charging_w: Array(n).fill(0),
      import_price: Array(n).fill(0.54), export_price: Array(n).fill(0.28),
    },
  };
  const st = (state, attributes = {unit_of_measurement: 'kW'}) => ({state: String(state), attributes});
  const hass = {config: {currency: 'AUD'}, locale: {time_format: '24'}, states: {
    b: st(5.2), s: st(6.1), h: st(1.8), g: st(-9.5), soc: st(88, {}),
    m: st('force_discharge', {remaining_minutes: 203, control_source: 'optimizer'}),
  }};
  const now_card = new T.PsNowCard();
  now_card._config = {weather: false, entities: {battery: 'b', solar: 's', home: 'h', grid: 'g', mode: 'm', soc: 'soc'}};
  now_card._hass = hass;
  now_card._api = () => data;
  now_card._render();
  const plan = new T.PsPlanCard();
  plan._config = {entities: {mode: 'm'}};
  plan._hass = hass;
  plan._api = () => data;
  plan._loadHistory = () => {};
  plan.querySelector = () => ({ addEventListener() {} });
  plan._render();
  const nextChip = (plan.innerHTML.match(/<span>Next control<\/span><b>([^<]*)<\/b>/) || [])[1] || '';
  console.log(JSON.stringify({
    html: now_card.innerHTML,
    headline: now_card.innerHTML.split('<h1>')[1].split('</h1>')[0],
    nextChip,
    keys: ['discharge', 'no_discharge', 'export', 'self_consumption', 'charge'].map(T.psActionKey),
  }));
""")
    assert out["headline"] == "Discharge requested by the optimiser."
    assert "Next it will power the home at" in out["html"], out["html"]
    assert "Next it will export at" not in out["html"]
    assert out["nextChip"].startswith("Power the home "), out["nextChip"]
    assert out["keys"] == ["export", "self", "export", "self", "charge"]


def test_right_now_in_monitoring_describes_battery_and_planned_action():
    """In monitoring mode nothing executes, so effective_current_action is the
    safe default (self_consumption). Observed 2026-11-01: the board said "The
    battery is powering the home." while the battery charged at 7 kW and the
    plan wanted to charge. The headline must follow battery power and the lead
    must state the plan's intent."""
    out = _run_board(r"""
  const now = Date.now();
  const step = 30 * 60000;
  const t0 = Math.floor(now / step) * step;
  const n = 8;
  const ts = Array.from({ length: n }, (_, i) => new Date(t0 + i * step).toISOString());
  const data = {
    enabled: true, monitoring_mode: true,
    current_action: 'self_consumption',
    effective_current_action: 'self_consumption',
    planned_current_action: 'charge',
    next_action: 'charge', next_action_time: new Date(now + 5 * 60000).toISOString(),
    next_actions: [
      { action: 'charge', timestamp: new Date(now + 5 * 60000).toISOString() },
      { action: 'export', timestamp: new Date(t0 + 4 * step).toISOString() },
    ],
    schedule: {
      timestamps: ts, soc: Array(n).fill(0.6),
      charge_w: ts.map((_, i) => (i < 4 ? 7000 : 0)),
      discharge_w: Array(n).fill(0), battery_consume_w: Array(n).fill(0),
      battery_export_w: ts.map((_, i) => (i >= 4 ? 3000 : 0)), ev_charging_w: Array(n).fill(0),
      import_price: Array(n).fill(0.3), export_price: Array(n).fill(0.05),
    },
  };
  T.psApiCache.set('power_sync/optimization', { at: Date.now(), data, promise: null });
  const st = (state, attributes = {}) => ({ state: String(state), attributes, last_updated: 'x' });
  const card = new T.PsNowCard();
  card._config = { entities: { soc: 'sensor.soc', battery: 'sensor.batt', mode: 'sensor.mode' } };
  const html = {};
  for (const [name, kw] of [['charging', -7.0], ['discharging', 2.0], ['idle', 0.0]]) {
    card._hass = {
      states: { 'sensor.soc': st(60), 'sensor.batt': st(kw, { unit_of_measurement: 'kW' }), 'sensor.mode': st('normal') },
      locale: { time_format: '24' }, config: {}, callApi: async () => data,
    };
    card._render();
    html[name] = card.innerHTML;
  }
  data.monitoring_mode = false;
  card._hass = {
    states: { 'sensor.soc': st(60), 'sensor.batt': st(-7.0, { unit_of_measurement: 'kW' }), 'sensor.mode': st('normal') },
    locale: { time_format: '24' }, config: {}, callApi: async () => data,
  };
  card._render();
  html.controlling = card.innerHTML;
  console.log(JSON.stringify(html));
""")
    headline = lambda h: h.split("<h1>")[1].split("</h1>")[0]
    assert headline(out["charging"]) == "The battery is charging."
    assert headline(out["discharging"]) == "The battery is powering the home."
    assert headline(out["idle"]) == "The battery is idle."
    for name in ("charging", "discharging", "idle"):
        html = out[name]
        assert "The plan would charge now." in html
        # psNextChange compares against the planned action: the repeated
        # charge is skipped and the export is announced conditionally.
        assert "Next it would export at" in html
        assert "Next it would charge" not in html
        assert "Next it will" not in html
        assert "The plan keeps this going until" not in html
    # Outside monitoring the executed action still drives the card; its
    # self-consumption headline follows the measured flow.
    controlling = out["controlling"]
    assert headline(controlling) == "The battery is charging."
    assert "The plan would" not in controlling
    assert "Next it will charge at" in controlling


def test_settings_editor_patch_preserves_other_values_and_encodes_one_percent():
    out = _run_board(r"""
  const dialog = new T.PsSettingsDialog();
  dialog._fields = ['charge_by_time_target_soc', 'charge_by_time_target_time'];
  dialog._values = { charge_by_time_target_soc: 80, charge_by_time_target_time: '17:00', enabled: true };
  const inputs = { charge_by_time_target_soc: { value: '1' }, charge_by_time_target_time: { value: '17:00' } };
  dialog.querySelector = sel => inputs[sel.match(/name="(.*?)"/)[1]];
  const charge = dialog._changes();
  dialog._fields = ['max_grid_export_w', 'allow_grid_charge'];
  dialog._values = { max_grid_export_w: 5000, allow_grid_charge: true };
  inputs.max_grid_export_w = { value: '' };
  inputs.allow_grid_charge = { checked: false };
  console.log(JSON.stringify({ charge, grid: dialog._changes() }));
""")
    assert out["charge"] == {
        "patch": {"charge_by_time_target_soc": 0.01},
        "expected": {"charge_by_time_target_soc": 1},
    }
    assert out["grid"]["patch"] == {"max_grid_export_w": None, "allow_grid_charge": False}


def test_solar_editor_accepts_fractional_tariffs_and_saves_only_edited_fields():
    out = _run_board(r"""
  const dialog = new T.PsSettingsDialog();
  const keys = ['surplus_calculation', 'max_export_price_cents', 'household_buffer_kw'];
  dialog._fields = T.PS_SETTING_EDITORS.solar.fields.filter(key => keys.includes(key));
  dialog._tariffUnit = 'p/kWh';
  dialog._values = { surplus_calculation: 'grid_based', max_export_price_cents: 15, household_buffer_kw: 0.5 };
  const inputs = { surplus_calculation: 'direct', max_export_price_cents: '14.25', household_buffer_kw: '0.5' };
  dialog.querySelector = sel => ({ value: inputs[sel.match(/name="(.*?)"/)[1]] });
  const fields = Object.fromEntries(dialog._fields.map(key => [key, dialog._fieldHtml(key)]));
  console.log(JSON.stringify({ fields, patch: dialog._changes().patch }));
""")
    tariff = out["fields"]["max_export_price_cents"]
    assert "p/kWh" in tariff
    assert 'step="any"' in tariff
    assert '<option value="direct"' in out["fields"]["surplus_calculation"]
    assert out["patch"] == {"surplus_calculation": "direct", "max_export_price_cents": 14.25}


def test_cost_neutral_supply_charge_label_shows_major_currency_per_day():
    """Ticket 467: the dashboard label must not read as cents."""
    out = _run_board(r"""
  const dialog = new T.PsSettingsDialog();
  dialog._values = { daily_supply_charge: 1.6662 };
  const html = {};
  for (const currency of ['AUD', 'GBP', undefined]) {
    dialog._hass = { config: currency ? { currency } : {} };
    html[currency || 'default'] = dialog._fieldHtml('daily_supply_charge');
  }
  console.log(JSON.stringify(html));
""")
    assert "Daily supply charge (AUD/day)" in out["AUD"]
    assert "Daily supply charge (GBP/day)" in out["GBP"]
    assert "Daily supply charge (AUD/day)" in out["default"]
    assert "not cents" in out["AUD"]


def test_daily_amount_fields_accept_sub_cent_values():
    """Ticket 244: a 0.01 step made the browser reject a 0.6745 supply charge."""
    out = _run_board(r"""
  const out = {};
  for (const key of ['daily_supply_charge', 'cost_neutral_daily_target']) {
    const dialog = new T.PsSettingsDialog();
    dialog._hass = { config: { currency: 'AUD' } };
    dialog._fields = [key];
    dialog._values = { [key]: 0.67 };
    dialog.querySelector = () => ({ value: '0.6745' });
    out[key] = { html: dialog._fieldHtml(key), ...dialog._changes() };
  }
  console.log(JSON.stringify(out));
""")
    # The target is stored to four decimals, so a finer step would fail readback.
    steps = {"daily_supply_charge": "any", "cost_neutral_daily_target": "0.0001"}
    assert out.keys() == steps.keys()
    for key, field in out.items():
        assert f'step="{steps[key]}"' in field["html"]
        assert 'min="0"' in field["html"]
        assert field["patch"] == {key: 0.6745}


def test_settings_save_requires_successful_write_and_matching_readback():
    out = _run_board(r"""
  (async () => {
    const results = {};
    for (const mode of ['success', 'rejected', 'stale', 'offline']) {
      const dialog = new T.PsSettingsDialog();
      const calls = [], busy = [], errors = [];
      let closed = false;
      dialog._editor = T.PS_SETTING_EDITORS.charge_by_time;
      dialog.isConnected = true;
      dialog._dialog = { close: () => { closed = true; } };
      dialog.querySelector = sel => sel === 'form' ? { reportValidity: () => true } : {};
      dialog._changes = () => ({ patch: { charge_by_time_target_soc: 0.01 }, expected: { charge_by_time_target_soc: 1 } });
      dialog._busy = value => { dialog._saving = value; busy.push(value); };
      dialog._error = message => errors.push(message);
      dialog._hass = { callApi: async (method, path, data) => {
        calls.push({ method, path, data });
        if (mode === 'offline') throw Error('Connection lost');
        if (method === 'POST') return mode === 'rejected' ? { success: false, error: 'Access denied' } : { success: true };
        return { success: true, config: { charge_by_time_target_soc: mode === 'stale' ? 80 : 1 } };
      } };
      await dialog._save();
      results[mode] = { calls, busy, errors, closed };
    }
    console.log(JSON.stringify(results));
  })().catch(err => { console.error(err); process.exit(1); });
""")
    assert out["success"]["closed"] is True
    assert out["success"]["errors"] == []
    assert [c["method"] for c in out["success"]["calls"]] == ["POST", "GET"]
    assert out["success"]["calls"][0]["data"] == {"charge_by_time_target_soc": 0.01}
    for mode in ("rejected", "stale", "offline"):
        assert out[mode]["closed"] is False
        assert out[mode]["errors"]
        assert out[mode]["busy"] == [True, False]
    assert len(out["rejected"]["calls"]) == 1


def test_settings_save_accepts_an_unset_grid_import_limit():
    """Ticket 483: no import limit reads back as null and must not block saving."""
    out = _run_board(r"""
  (async () => {
    const results = {};
    for (const [name, before, typed, after] of [
      ['untouched', null, null, null], ['blank', null, '', null], ['zero', null, '0', null],
      ['cleared', 7000, '0', null], ['clearedBlank', 7000, '', null], ['stale', 7000, '0', 7000], ['set', null, '7000', 7000],
      ['planned', 0, '0', 0],
    ]) {
      const dialog = new T.PsSettingsDialog();
      const posts = [], errors = [], nodes = {};
      let closed = false, importLimit = before, blocked = false;
      dialog.isConnected = true;
      dialog._gateFields = async fields => ({ fields, hidden: false });
      dialog._busy = () => {};
      dialog._error = message => errors.push(message);
      const opener = { closest: () => ({}), getRootNode: () => ({}) };
      dialog.querySelectorAll = () => [];
      dialog.querySelector = sel => {
        const field = sel.match(/name="(.*?)"/)?.[1];
        if (field === 'block_battery_export') return { checked: true };
        if (field) return { value: typed ?? nodes['[data-body]'].innerHTML.match(/name="max_grid_import_w"[^>]*value="(.*?)"/)[1] };
        return nodes[sel] ||= {
          addEventListener() {}, removeAttribute() {}, showModal() {}, focus() {},
          close() { closed = true; }, reportValidity: () => true, getRootNode: () => ({}),
        };
      };
      const hass = { callApi: async (method, path, data) => {
        if (method === 'POST') { posts.push(data); blocked = true; importLimit = after; return { success: true }; }
        return { success: true, block_battery_export: blocked, config: { max_grid_import_w: importLimit } };
      } };
      await dialog.open(hass, { editor: 'optimizer', label: 'Smart Optimization' }, opener);
      const required = /name="max_grid_import_w"[^>]*required/.test(nodes['[data-body]'].innerHTML);
      await dialog._save();
      results[name] = { posts, errors, closed, required };
    }
    console.log(JSON.stringify(results));
  })().catch(err => { console.error(err); process.exit(1); });
""")
    for name in ("untouched", "blank", "zero", "planned"):
        assert out[name] == {
            "posts": [{"block_battery_export": True}],
            "errors": [],
            "closed": True,
            "required": False,
        }, name
    for name in ("cleared", "clearedBlank"):
        assert out[name]["posts"] == [{"max_grid_import_w": 0, "block_battery_export": True}]
        assert out[name]["closed"] is True, name
    assert out["set"]["posts"][0]["max_grid_import_w"] == 7000
    assert out["set"]["closed"] is True
    # A limit that did not clear is still reported.
    assert out["stale"]["closed"] is False
    assert "could not be confirmed" in out["stale"]["errors"][0]


def test_settings_offer_the_export_limit_confirmation_ticket_244():
    """The dashboard shows and saves it, or says why it is not needed."""
    out = _run_board(r"""
  (async () => {
    const results = {};
    for (const [name, saved, gateway, tesla] of [
      ['offered', false, null, true], ['covered', false, 5, true],
      ['onAndCovered', true, 5, true], ['otherBattery', undefined, undefined, false],
    ]) {
      const dialog = new T.PsSettingsDialog();
      const posts = [], errors = [], nodes = {};
      let closed = false, value = saved;
      dialog.isConnected = true;
      dialog._busy = () => {};
      dialog._error = message => errors.push(message);
      const opener = { closest: () => ({}), getRootNode: () => ({}) };
      dialog.querySelectorAll = () => [];
      dialog.querySelector = sel => {
        const field = sel.match(/name="(.*?)"/)?.[1];
        if (field === 'export_limit_enforced') return { checked: !saved };
        if (field) return { value: '5000' };
        return nodes[sel] ||= {
          addEventListener() {}, removeAttribute() {}, showModal() {}, focus() {},
          close() { closed = true; }, reportValidity: () => true, getRootNode: () => ({}),
        };
      };
      const hass = { callApi: async (method, path, data) => {
        if (method === 'POST') { posts.push(data); value = data.export_limit_enforced; return { success: true }; }
        return { success: true, config: { max_grid_export_w: 5000 },
          ...(tesla ? { export_limit_enforced: value, powerwall_export_limit_kw: gateway } : {}) };
      } };
      await dialog.open(hass, { editor: 'optimizer', label: 'Smart Optimization' }, opener);
      const html = nodes['[data-body]'].innerHTML;
      await dialog._save();
      results[name] = { posts, errors, closed, shown: html.includes('name="export_limit_enforced"'),
        hint: html.includes('own 5 kW limit') };
    }
    console.log(JSON.stringify(results));
  })().catch(err => { console.error(err); process.exit(1); });
""")
    assert out["offered"] == {
        "posts": [{"export_limit_enforced": True}], "errors": [], "closed": True,
        "shown": True, "hint": False,
    }
    assert out["covered"] == {
        "posts": [], "errors": [], "closed": True, "shown": False, "hint": True,
    }
    # Turning it off hides the field on reload; the save must still confirm.
    assert out["onAndCovered"] == {
        "posts": [{"export_limit_enforced": False}], "errors": [], "closed": True,
        "shown": True, "hint": False,
    }
    assert out["otherBattery"]["shown"] is False
    assert out["otherBattery"]["hint"] is False


def test_settings_toggle_keeps_entity_index_when_an_earlier_row_is_missing():
    out = _run_board(r"""
  const card = new T.PsSettingsCard();
  card._config = { rows: [
    { kind: 'switch', entity: 'switch.missing', label: 'Missing' },
    { kind: 'switch', entity: 'switch.charge', label: 'Charge by time', editor: 'charge_by_time' },
  ] };
  card._hass = { states: { 'switch.charge': { state: 'on' } } };
  card._render();
  const calls = [];
  card._call = (...args) => calls.push(args);
  const btn = { dataset: { i: '1' }, getAttribute: () => 'true', setAttribute() {} };
  card._onClick({ target: { closest: sel => sel === 'button[data-i]' ? btn : null } });
  console.log(JSON.stringify({ html: card.innerHTML, calls }));
""")
    assert 'data-editor="1"' in out["html"]
    assert 'aria-haspopup="dialog"' in out["html"]
    assert out["calls"] == [["homeassistant", "turn_off", {"entity_id": "switch.charge"}]]


def test_solar_configuration_stays_in_existing_ev_mode_without_changing_session_policy():
    script = (
        "const fs = require('fs'); const vm = require('vm');"
        + BROWSER_STUBS
        + "vm.createContext(context);"
        + f"vm.runInContext(fs.readFileSync({json.dumps(str(STRATEGY_PATH))}, 'utf8'), context);"
        + r"""
  const Panel = vm.runInContext('PowerSyncEVPanel', context);
  const panel = new Panel();
  panel.getRootNode = () => ({ host: { localName: 'power-sync-board' } });
  panel._data = { solarConfig: { enabled: false, household_buffer_kw: 0.5 }, priceSettings: {}, scheduledSettings: {}, autoStatus: { settings: {} } };
  const dashboard = panel._modeSectionsHtml();
  let event;
  panel.dispatchEvent = value => { event = value; };
  const opener = {};
  panel._openSolarSettings(opener);
  const calls = [];
  panel._selectedLoadpoint = () => ({ loadpoint_id: 'car' });
  panel._runCommand = (...args) => calls.push(args);
  panel._startPolicy();
  panel.getRootNode = () => ({ host: { localName: 'classic-layout' } });
  const classic = panel._modeSectionsHtml();
  console.log(JSON.stringify({ dashboard, classic, event, calls }));
"""
    )
    out = _run(script)
    assert 'data-action="configure-solar"' in out["dashboard"]
    assert 'data-setting="solar:enabled"' in out["dashboard"]
    assert 'data-setting="solar:household_buffer_kw"' not in out["dashboard"]
    assert 'data-setting="solar:household_buffer_kw"' in out["classic"]
    assert out["event"]["type"] == "ps-settings-open"
    assert out["event"]["detail"]["row"]["editor"] == "solar"
    assert out["event"]["composed"] is True
    assert len(out["calls"]) == 1
    assert out["calls"][0][2]["command"] == "start_policy_charging"
    assert out["calls"][0][2]["policy"] == "solar_only"


def test_ev_panel_shared_circuit_matches_the_app_and_saves_with_readback():
    script = (
        "const fs = require('fs'); const vm = require('vm');"
        + BROWSER_STUBS
        + "vm.createContext(context);"
        + f"vm.runInContext(fs.readFileSync({json.dumps(str(STRATEGY_PATH))}, 'utf8'), context);"
        + r"""
  const Panel = vm.runInContext('PowerSyncEVPanel', context);
  const from = vm.runInContext('_sharedCircuitFrom', context);
  const ok = value => ({ status: 'fulfilled', value });
  const parsed = {
    on: from(ok({ success: true, shared_circuit_supported: true, settings: { shared_circuit_enabled: true, shared_circuit_limit_amps: 32 } })),
    old: from(ok({ success: true, settings: { shared_circuit_enabled: false } })),
    failed: from({ status: 'rejected', reason: new Error('404') }),
  };
  const panel = new Panel();
  panel._data = { sharedCircuit: { enabled: false, limit: 32 } };
  const off = panel._sharedCircuitHtml(2);
  const none = panel._sharedCircuitHtml(0);
  panel._data = { sharedCircuit: { enabled: true, limit: 32 } };
  const on = panel._sharedCircuitHtml(2);
  const keptWithoutCars = panel._sharedCircuitHtml(0);
  panel._sharedCircuitDraft = '3';
  const invalid = panel._sharedCircuitHtml(2);
  panel._sharedCircuitDraft = null;
  let stored = { shared_circuit_enabled: false, shared_circuit_limit_amps: 32, phase_type: 'single' };
  const posts = [];
  panel._hass = { callApi: async (method, path, body) => {
    if (method === 'POST') { posts.push([path, body]); stored = { ...stored, ...body }; }
    return { success: true, shared_circuit_supported: true, settings: stored };
  } };
  panel._loadData = async () => {};
  panel._cacheKey = () => 'k';
  panel._scheduleRender = () => {};
  (async () => {
    const saved = await panel._saveSharedCircuit({ shared_circuit_enabled: true });
    const notice = panel._notice;
    stored.shared_circuit_limit_amps = 40;  // Home Assistant ignores the write.
    panel._hass.callApi = async (method, path, body) => {
      if (method === 'POST') posts.push([path, body]);
      return { success: true, settings: { ...stored, shared_circuit_limit_amps: 32 } };
    };
    const rejected = await panel._saveSharedCircuit({ shared_circuit_limit_amps: 40 });
    console.log(JSON.stringify({ parsed, off, none, on, keptWithoutCars, invalid, saved, notice, rejected, error: panel._notice, posts }));
  })();
"""
    )
    out = _run(script)
    assert out["parsed"] == {"on": {"enabled": True, "limit": 32}, "old": None, "failed": None}
    assert "Chargers share one circuit" in out["off"]
    assert "Share one circuit" in out["off"]
    assert "Splits one circuit's limit between cars." in out["off"]
    assert 'role="switch"' in out["off"] and "checked" not in out["off"]
    assert "data-shared-circuit-limit" not in out["off"]
    assert ">Off<" in out["off"]
    assert out["none"] == ""
    assert "On · 32 A shared" in out["on"]
    assert "checked" in out["on"] and "Circuit limit (A)" in out["on"]
    assert "Breaker or load-sharing limit, whichever is lower." in out["on"]
    assert "data-shared-circuit-limit" in out["keptWithoutCars"]
    assert "Enter a whole number from 6 to 400 A." in out["invalid"]
    assert out["saved"] is True
    assert "confirmed by Home Assistant" in out["notice"]["message"]
    assert out["rejected"] is False
    assert out["error"]["type"] == "error"
    assert out["posts"] == [
        ["power_sync/ev/home_power/settings", {"shared_circuit_enabled": True}],
        ["power_sync/ev/home_power/settings", {"shared_circuit_limit_amps": 40}],
    ]


def test_picked_run_for_time_is_saved_and_survives_reopening_the_dashboard():
    """Ticket 272: the chips saved only the discharge select while the card
    reads the charge select, so every new card went back to 30 minutes and the
    Force Charge switch kept using 30 too."""
    out = _run_board(r"""
  const calls = [], states = {
    'select.charge': { state: '30', attributes: { options: ['5', '30', '60', '120', '240'] } },
    'select.discharge': { state: 'Custom', attributes: { options: ['5', '30', '60', '120', '240', 'Custom'] } },
    'number.custom': { state: '1', attributes: { min: 1, max: 1440, step: 1 } },
  };
  let active = 0, overlapped = false;
  const hass = { states, locale: {}, config: {}, callApi: async () => null,
    callService: async (domain, service, data) => {
      calls.push([service, data]);
      if (service !== 'select_option') return;
      overlapped ||= active > 0; active += 1;
      await new Promise(r => setTimeout(r, 1));
      states[data.entity_id] = { ...states[data.entity_id], state: data.option };
      active -= 1;
    } };
  const open = () => { const c = new T.PsControlsCard();
    c.config = { entities: { chargeDuration: 'select.charge', dischargeDuration: 'select.discharge', customDischarge: 'number.custom' } };
    c.hass = hass; return c; };
  const click = (c, selector, dataset) => c._onClick({ target: { closest: s => (s === selector ? { dataset } : null) } });
  const wait = () => new Promise(r => setTimeout(r, 25));
  (async () => {
    const first = open();
    click(first, 'button[data-min]', { min: '120' });
    const label = first._timingRequest().label;
    await wait();
    const saved = [states['select.charge'].state, states['select.discharge'].state];
    calls.length = 0;
    const reopened = open();
    for (const kind of ['charge', 'discharge', 'hold']) {
      click(reopened, 'button[data-kind]', { kind }); click(reopened, 'button[data-kind]', { kind });
    }
    await wait();
    const commands = calls.slice();
    click(reopened, 'button[data-min]', { min: '60' });
    click(reopened, 'button[data-min]', { min: '240' });
    await wait();
    console.log(JSON.stringify({ label, saved, commands, overlapped,
      last: [states['select.charge'].state, states['select.discharge'].state] }));
  })();
""")
    assert out["saved"] == ["120", "120"]
    assert out["commands"] == [["force_charge", {"duration": "120"}],
                               ["force_discharge", {"duration": "120"}],
                               ["hold_battery_soc", {"duration": "120"}]]
    assert out["last"] == ["240", "240"]
    assert out["label"].startswith("for 2")
    assert out["overlapped"] is False


def test_run_for_follows_the_saved_duration_until_a_chip_is_picked():
    out = _run_board(r"""
  const card = new T.PsControlsCard(), seen = [];
  card.config = { entities: { chargeDuration: 'select.charge' } };
  const show = states => { card.hass = { states, locale: {}, config: {}, callApi: async () => null, callService: async () => {} };
    seen.push(card._timingRequest().data.duration); };
  const options = ['5', '30', '45', '60', '90'];
  show({ 'select.charge': { state: 'unavailable', attributes: {} } });
  show({ 'select.charge': { state: '60', attributes: { options } } });
  show({ 'select.charge': { state: '45', attributes: { options } } });
  card._onClick({ target: { closest: s => (s === 'button[data-min]' ? { dataset: { min: '720' } } : null) } });
  show({ 'select.charge': { state: '90', attributes: { options } } });
  console.log(JSON.stringify({ seen }));
""")
    assert out["seen"] == ["30", "60", "45", "720"]


def test_custom_duration_plus_moves_one_minute():
    out = _run_board(r"""
  const card = new T.PsControlsCard(), calls = [];
  card.config = {entities: {customDischarge: 'number.custom', dischargeDuration: 'select.duration'}};
  card.hass = {states: {
    'number.custom': {state: '1', attributes: {min: 1, max: 1440, step: 1}},
    'select.duration': {state: 'Custom', attributes: {options: ['30', 'Custom']}},
  }, callService: async (domain, service, data) => calls.push(data)};
  card._onClick({target: {closest: sel => sel === 'button[data-step]' ? {dataset: {step: 'custom', d: '1'}} : null}});
  setTimeout(() => console.log(JSON.stringify({calls})), 0);
""")
    assert out["calls"] == [{"entity_id": "number.custom", "value": 2}]


def test_custom_editor_applies_to_charge_discharge_but_not_hold_and_clears_confirmation():
    out = _run_board(r"""
  const calls = [], card = new T.PsControlsCard();
  card.config = {entities: {chargeDuration: 'select.charge', forcePower: 'number.power'}};
  card.hass = {states: {'select.charge': {state: '30', attributes: {options: ['30']}}, 'number.power': {state: '2', attributes: {step: .05}}},
    config: {time_zone: 'Australia/Brisbane'}, callService: async (domain, service, data) => calls.push([service, data])};
  const click = (selector, dataset) => card._onClick({target: {closest: sel => sel === selector ? {dataset} : null}});
  const press = kind => click('button[data-kind]', {kind});
  click('[data-custom-toggle]', {});
  card._onTimingInput({target: {dataset: {timingInput: 'hours'}, value: '1'}});
  card._onTimingInput({target: {dataset: {timingInput: 'minutes'}, value: '17'}});
  press('charge');
  card._onTimingInput({target: {dataset: {timingInput: 'minutes'}, value: '18'}});
  press('charge');
  const beforeConfirm = calls.length;
  press('charge'); press('discharge'); press('discharge'); press('hold'); press('hold');
  card._onTimingInput({target: {dataset: {timingInput: 'minutes'}, value: ''}});
  press('charge'); press('charge');
  const invalidCalls = calls.length;
  click('button[data-min]', {min: '30'}); press('charge'); press('charge');
  setTimeout(() => console.log(JSON.stringify({calls, beforeConfirm, invalidCalls})), 0);
""")
    assert out["beforeConfirm"] == 0
    assert out["invalidCalls"] == 3
    assert out["calls"] == [
        ["force_charge", {"duration": "78", "power_w": 2000}],
        ["force_discharge", {"duration": "78", "power_w": 2000}],
        ["hold_battery_soc", {"duration": "30"}],
        ["force_charge", {"duration": "30", "power_w": 2000}],
    ]


def test_until_preview_matches_ha_timezone_instead_of_browser_timezone():
    out = _run_board(r"""
  const sample = (zone, now, until) => T.psUntilPreview(until, zone, Date.parse(now));
  console.log(JSON.stringify({
    today: sample('Australia/Brisbane', '2026-10-31T08:00:20Z', '18:30'),
    tomorrow: sample('Australia/Brisbane', '2026-10-31T13:50:00Z', '00:10'),
    equal: sample('Australia/Brisbane', '2026-10-31T08:30:00Z', '18:30'),
    fold: sample('America/New_York', '2026-11-01T05:45:00Z', '01:30'),
    gap: sample('America/New_York', '2026-03-08T07:00:00Z', '02:30'),
    long: sample('America/New_York', '2026-11-01T04:00:00Z', '00:00'),
    invalid: sample('Australia/Brisbane', '2026-10-31T08:00:00Z', '24:00'),
    nozone: sample(null, '2026-10-31T08:00:00Z', '18:30'),
  }));
""")
    assert out["today"]["minutes"] == 30
    assert "today" in out["today"]["label"]
    assert out["tomorrow"]["minutes"] == 20
    assert "tomorrow" in out["tomorrow"]["label"]
    assert out["equal"]["minutes"] == 1440
    assert out["fold"]["minutes"] == 45
    assert out["gap"]["minutes"] == 1410
    assert all("error" in out[key] for key in ("long", "invalid", "nozone"))


def test_until_sends_clock_time_only_and_power_changes_rearm_confirmation():
    out = _run_board(r"""
  const calls = [], card = new T.PsControlsCard();
  card.config = {entities: {forcePower: 'number.power'}};
  card.hass = {states: {'number.power': {state: '1'}}, config: {time_zone: 'Australia/Brisbane'},
    callService: async (domain, service, data) => calls.push([service, data])};
  card._customEnabled = true; card._timingMode = 'until'; card._until = '18:30';
  const press = kind => card._onClick({target: {closest: sel => sel === 'button[data-kind]' ? {dataset: {kind}} : null}});
  press('charge');
  card.hass.states['number.power'].state = '2';
  press('charge');
  const beforeConfirm = calls.length;
  press('charge'); press('discharge'); press('discharge');
  setTimeout(() => console.log(JSON.stringify({calls, beforeConfirm})), 0);
""")
    assert out["beforeConfirm"] == 0
    assert out["calls"] == [
        ["force_charge", {"until": "18:30", "power_w": 2000}],
        ["force_discharge", {"until": "18:30", "power_w": 2000}],
    ]


def test_classic_controls_keep_custom_charge_duration_and_finish_time_entry():
    script = (
        "const fs = require('fs'); const vm = require('vm');" + BROWSER_STUBS
        + f"vm.createContext(context); vm.runInContext(fs.readFileSync({json.dumps(str(STRATEGY_PATH))}, 'utf8'), context);"
        + r"""
  const states = {
    'number.power_sync_force_discharge_custom_duration': {state: '77'},
    'select.power_sync_force_discharge_duration': {state: 'Custom'},
    'select.power_sync_force_charge_duration': {state: '30'},
  };
  context.hass = {states};
  const controls = vm.runInContext('_batteryControls(hass)', context);
  const cards = controls.cards.flatMap(c => c.cards || [c]);
  const charge = cards.find(c => c.tap_action?.service === 'power_sync.force_charge');
  const duration = new Function('states', charge.tap_action.data.duration.slice(3, -3))(states);
  console.log(JSON.stringify({duration, until: cards.some(c => c.type === 'custom:power-sync-until-controls'),
    editable: cards.some(c => c.type === 'entities' && c.entities?.some(e => e.entity === 'number.power_sync_force_discharge_custom_duration'))}));
"""
    )
    out = _run(script)
    assert out == {"duration": "77", "until": True, "editable": True}


def test_plan_history_distinguishes_solar_and_keeps_unknown_sources_generic():
    out = _run_board(r"""
  const now = Date.now(), base = now - 2 * 3600000;
  const id = name => `sensor.${name}`;
  const cases = [
    [-2000, 0, 3000], [-2000, -500, 3000], [-2000, 300, 1800],
    [-2000, 301, 3000], [-2000, 1500, 3000], [-2000, 0, 0],
    [-2000, 0, 1000], [-2000, NaN, 3000], [-2000, 0, NaN],
    [NaN, 0, 3000], [2000, -1000, 3000], [2000, 0, 0], [0, 0, 3000],
  ];
  const results = {};
  for (const unit of ['W', 'kW']) {
    const card = new T.PsPlanCard();
    card._config = { entities: { battery: id('battery'), grid: id('grid'), solar: id('solar') } };
    card._hass = { states: Object.fromEntries(['battery', 'grid', 'solar'].map(name => [id(name), {attributes: {unit_of_measurement: unit}}])) };
    card._hist = Object.fromEntries(['battery', 'grid', 'solar'].map((name, j) => [id(name), cases.map((c, i) => [base + i * 300000, c[j] / (unit === 'kW' ? 1000 : 1)])]));
    const model = card._buildModel({schedule: {}});
    const midnight = new Date(new Date().getFullYear(), new Date().getMonth(), new Date().getDate()).getTime();
    results[unit] = cases.map((_, i) => model.act((base + i * 300000 - midnight) / 3600000));
  }
  console.log(JSON.stringify(results));
""")
    expected = ["solar", "solar", "solar", "charge", "charge", "charge",
                "charge", "charge", "charge", "", "export", "self", "hold"]
    assert out == {"W": expected, "kW": expected}


def test_plan_past_cells_show_the_main_activity_not_a_price_change_gap():
    """A one-minute export pause at each 5-minute price must not label the cell."""
    out = _run_board(r"""
  const today = new Date();
  const midnight = new Date(today.getFullYear(), today.getMonth(), today.getDate()).getTime();
  const nowH = (Date.now() - midnight) / 3600000;
  const start = Math.floor(nowH * 4) / 4 - 1;
  const at = min => midnight + start * 3600000 + min * 60000;
  const id = name => `sensor.${name}`;
  const card = new T.PsPlanCard();
  card._config = { entities: { battery: id('battery'), grid: id('grid'), solar: id('solar') } };
  card._hass = { states: Object.fromEntries(['battery', 'grid', 'solar'].map(n => [id(n), {attributes: {unit_of_measurement: 'kW'}}])) };
  const battery = [], grid = [];
  // First cell: export, with a solar charge pause at each price change.
  for (const m of [0, 5, 10]) {
    battery.push([at(m), -1.6], [at(m + 1.2), 8]);
    grid.push([at(m), 0.1], [at(m + 1.2), -9.2]);
  }
  // Second cell: solar charging. Third: readings unavailable.
  battery.push([at(15), -1.6], [at(30), NaN]);
  grid.push([at(15), 0], [at(30), NaN]);
  card._hist = { [id('battery')]: battery, [id('grid')]: grid, [id('solar')]: [[at(0), 2]] };
  const m = card._buildModel({schedule: {}});
  console.log(JSON.stringify({
    point: m.act(start + 0.01),
    cells: [0, 0.25, 0.5].map(o => m.cellAct(start + o + 0.01)),
  }));
""")
    assert out == {"point": "solar", "cells": ["export", "solar", ""]}


def test_plan_shows_measured_car_charging_in_past_cells():
    """#480: the car row keeps its history, like the battery row."""
    out = _run_board(r"""
  const today = new Date();
  const midnight = new Date(today.getFullYear(), today.getMonth(), today.getDate()).getTime();
  const nowH = (Date.now() - midnight) / 3600000;
  const start = Math.floor(nowH * 4) / 4 - 2;
  const at = min => midnight + start * 3600000 + min * 60000;
  const build = (unit, ev) => {
    const card = new T.PsPlanCard();
    card._config = { entities: { ev: 'sensor.ev' } };
    card._hass = { states: { 'sensor.ev': {attributes: {unit_of_measurement: unit}} } };
    card._hist = { 'sensor.ev': ev };
    return card._buildModel({schedule: {}});
  };
  const cells = m => [0, 0.25, 0.5, 0.75].map(o => {
    const v = m.car(start + o + 0.01);
    return Number.isFinite(v) ? Math.round(v * 10) / 10 : null;
  });
  // 7 kW, then standby draw, then unavailable, then discharging to the home.
  const series = k => [[at(0), 7 * k], [at(15), 0.05 * k], [at(30), NaN], [at(45), -3 * k]];
  const kw = build('kW', series(1)), w = build('W', series(1000));
  const idle = build('kW', [[at(0), 0]]), none = build('kW', undefined);
  console.log(JSON.stringify({ kw: cells(kw), w: cells(w),
    rows: [kw, w, idle, none].map(m => m.hasCar), future: kw.car(nowH + 1) }));
""")
    assert out["kw"] == [7, 0, None, 0]
    assert out["w"] == out["kw"]
    assert out["rows"] == [True, True, False, False]
    assert out["future"] == 0


@pytest.mark.parametrize("time_format", ["12", "24"])
@pytest.mark.parametrize("width", [300, 360, 480, 600, 900, 1200])
def test_plan_hour_labels_do_not_overlap(width, time_format):
    """#480: 12-hour labels ran into each other on a phone."""
    out = _run_board(r"""
  class El {
    constructor(tag = '') { this.tag = tag; this.children = []; this.attrs = {}; this.style = {}; }
    appendChild(el) { this.children.push(el); }
    setAttribute(k, v) { this.attrs[k] = v; }
    set textContent(v) { this.text = v; this.children = []; }
    get textContent() { return this.text || ''; }
  }
  context.document.createElementNS = (_, tag) => new El(tag);
  const card = new T.PsPlanCard();
  card._hass = {locale: {language: 'en-US', time_format: 'FORMAT'}, config: {}};
  const svg = new El('svg'); svg.clientWidth = WIDTH; svg.clientHeight = 320;
  card.querySelector = s => s === 'svg.dayline' ? svg : null;
  card._model = card._buildModel({schedule: {}});
  card._draw();
  console.log(JSON.stringify(svg.children
    .filter(e => e.tag === 'text' && e.attrs.y === 316)
    .map(e => [e.attrs.x, e.textContent])));
""".replace("FORMAT", time_format).replace("WIDTH", str(width)))
    assert len(out) >= 2
    # 11px monospace digits are about 6.6px wide.
    for (x0, a), (x1, b) in zip(out, out[1:]):
        assert x1 - x0 >= (len(a) + len(b)) / 2 * 6.6 + 4, out


def test_plan_requests_solar_history_and_preserves_unavailable_gaps():
    out = _run_board(r"""
  (async () => {
    const card = new T.PsPlanCard();
    card._config = {entities: {solar: 'sensor.solar', battery: 'sensor.battery', grid: 'sensor.grid', ev: 'sensor.ev'}};
    let requested;
    card._hass = {states: {}, callApi: async (_, path) => {
      requested = path;
      return [[
        {entity_id: 'sensor.solar', last_changed: '2026-11-06T00:00:00Z', state: '3000'},
        {last_changed: '2026-11-06T00:05:00Z', state: 'unavailable'},
        {last_changed: '2026-11-06T00:10:00Z', state: null},
      ]];
    }};
    card._invalidate = () => {};
    card._loadHistory();
    await new Promise(resolve => setTimeout(resolve, 0));
    console.log(JSON.stringify({requested, values: card._hist['sensor.solar'].map(p => p[1])}));
  })();
""")
    assert "sensor.solar" in out["requested"]
    assert out["values"] == [3000, None, None]


def test_shared_charger_selector_and_vehicle_editor_send_profile_scoped_payloads():
    script = (
        "const fs = require('fs'); const vm = require('vm');"
        + BROWSER_STUBS
        + "vm.createContext(context);"
        + f"vm.runInContext(fs.readFileSync({json.dumps(str(STRATEGY_PATH))}, 'utf8'), context);"
        + r"""
  (async () => {
    const Panel = vm.runInContext('PowerSyncEVPanel', context);
    const panel = new Panel();
    panel._data = {sharedCharger: {available: true, enabled: true, selection_allowed: true,
      selected_vehicle_id: 'byd', profiles: [
        {id: 'byd', name: 'BYD <ATTO>', soc_entity: 'sensor.byd_soc', battery_capacity_kwh: 60},
        {id: 'zeekr', name: 'Zeekr', soc_entity: 'sensor.zeekr_soc', battery_capacity_kwh: 86}
      ]}};
    const html = panel._sharedChargerHtml();
    const canStartSelected = panel._canStart({loadpoint_id: 'generic_ev', connected: true});
    panel._data.sharedCharger.selected_vehicle_id = null;
    const canStartUnselected = panel._canStart({loadpoint_id: 'generic_ev', connected: true});
    panel._data.sharedCharger.selected_vehicle_id = 'byd';
    const calls = [];
    panel._runCommand = (...args) => calls.push(args);
    panel.shadowRoot.querySelector = selector => ({value: {
      '[data-shared-name]': 'Zeekr', '[data-shared-soc]': 'sensor.zeekr_soc',
      '[data-shared-capacity]': '86'
    }[selector]});
    await panel._saveSharedVehicle(true);
    await panel._saveSharedVehicle(false);
    panel._data.sharedCharger.selection_allowed = false;
    panel._data.sharedCharger.selection_block_reason = 'Stop charging first';
    const blocked = panel._sharedChargerHtml();
    console.log(JSON.stringify({html, calls, blocked, canStartSelected, canStartUnselected}));
  })();
"""
    )
    out = _run(script)
    assert out["canStartSelected"] is True and out["canStartUnselected"] is False
    assert 'value="byd" selected' in out["html"]
    assert 'value="zeekr"' in out["html"]
    assert "BYD &lt;ATTO&gt;" in out["html"]
    assert out["calls"][0][2] == {
        "operation": "save", "vehicle_id": None, "name": "Zeekr",
        "soc_entity": "sensor.zeekr_soc", "battery_capacity_kwh": 86,
    }
    assert out["calls"][1][2]["vehicle_id"] == "byd"
    assert 'data-connected-vehicle disabled' in out["blocked"]
    assert 'Stop charging first' in out["blocked"]


def test_native_inverter_controls_confirm_and_route_without_button_card():
    out = _run_board(r"""
      (async () => {
        const calls = [], toasts = [];
        const card = new T.PsInverterControlsCard();
        card._config = {entities: {inverter: 'sensor.power_sync_inverter_status'}};
        card._hass = {states: {'sensor.power_sync_inverter_status': {state: 'online'}},
          callService: async (...args) => { calls.push(args); }};
        card._toast = text => toasts.push(text);
        const click = action => card._onClick({target: {closest: () => ({dataset: {inverterAction: action}})}});
        card._render();
        const html = card.innerHTML;
        for (const action of ['load_following', 'shutdown', 'restore']) {
          const before = calls.length;
          await click(action);
          if (calls.length !== before) throw Error('first tap dispatched');
          await click(action);
        }
        for (const state of ['unavailable', 'unknown', 'offline', 'error']) {
          card._hass.states['sensor.power_sync_inverter_status'].state = state;
          await click('shutdown'); await click('shutdown');
        }
        card.disconnectedCallback();
        console.log(JSON.stringify({calls, toasts, html}));
      })();
    """)
    assert out['calls'] == [
        ['power_sync', 'curtail_inverter', {'mode': 'load_following'}],
        ['power_sync', 'curtail_inverter', {'mode': 'shutdown'}],
        ['power_sync', 'restore_inverter', {}],
    ]
    assert 'Load Follow' in out['html'] and '>Stop<' in out['html'] and '>Restore<' in out['html']
    assert all('Request sent' in message for message in out['toasts'])


def test_strategy_uses_native_inverter_controls():
    script = _strategy_script(board_missing=False).replace(
        "'sensor.power_sync_battery_level': s(69,", "'sensor.power_sync_inverter_status': s('online'), 'sensor.power_sync_battery_level': s(69,"
    ).replace("type: top.type,", "inverter: cards.find(c => c.key === 'acinv'), type: top.type,")
    result = subprocess.run(['node', '-e', script, str(STRATEGY_PATH)], check=True, capture_output=True, text=True)
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out['inverter']['native'] == 'ps-inverter-controls-card'
    assert out['inverter']['config']['entities']['inverter'] == 'sensor.power_sync_inverter_status'


@pytest.mark.parametrize(
    ("dc", "inverter"), [(True, True), (True, False), (False, True)]
)
def test_solar_curtailment_card_needs_no_button_card(dc, inverter):
    """Ticket 486: without HACS button-card the card read "Configuration error"."""
    extra = ("'sensor.power_sync_solar_curtailment': s('Normal')," if dc else "") + (
        "'sensor.power_sync_inverter_status': s('Curtailment Pending')," if inverter else ""
    )
    script = _strategy_script(board_missing=False).replace(
        "'sensor.power_sync_battery_level': s(69,", extra + "'sensor.power_sync_battery_level': s(69,"
    ).replace(
        "type: top.type,",
        "curtail: cards.find(c => c.key === 'curtail'), everyCard: JSON.stringify(cards), type: top.type,",
    )
    result = subprocess.run(['node', '-e', script, str(STRATEGY_PATH)], check=True, capture_output=True, text=True)
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out['curtail']['native'] == 'ps-curtailment-card'
    assert out['curtail']['config']['entities'] == {
        'dc': 'sensor.power_sync_solar_curtailment' if dc else None,
        'inverter': 'sensor.power_sync_inverter_status' if inverter else None,
    }
    assert "'ps-curtailment-card': PsCurtailmentCard" in BOARD_PATH.read_text()
    # Nothing on the board may depend on, or ask for, button-card.
    assert 'button-card' not in out['everyCard']


def test_solar_curtailment_card_separates_request_from_confirmed_effect():
    out = _run_board(r"""
      const show = (dc, attributes, ac, acAttributes = {}) => {
        const card = new T.PsCurtailmentCard();
        card._config = {entities: {dc: 'sensor.dc', inverter: 'sensor.ac'}};
        card._hass = {states: {
          ...(dc ? {'sensor.dc': {state: dc, attributes}} : {}),
          ...(ac ? {'sensor.ac': {state: ac, attributes: acAttributes}} : {}),
        }};
        card._render();
        return card.innerHTML;
      };
      console.log(JSON.stringify({
        unconfirmed: show('Active', {effect_confirmed: false}),
        confirmed: show('Active', {effect_confirmed: true}),
        pending: show('Pending', {}),
        unavailable: show('unavailable', {}),
        both: show('Normal', {}, 'Curtailment Pending', {power_limit_percent: 12, ac_power_complete: false}),
        noLimit: show(null, {}, 'Normal', {power_limit_percent: null}),
        offline: show(null, {}, 'Offline', {power_limit_percent: 100}),
        none: show(),
      }));
    """)
    assert 'Curtailment requested' in out['unconfirmed'] and 'has not confirmed' in out['unconfirmed']
    assert '>Curtailed<' in out['confirmed']
    assert '>Pending<' in out['pending']
    assert '>Unavailable<' in out['unavailable'] and 'Normal' not in out['unavailable']
    assert '>Normal<' in out['both'] and '>Curtailment Pending<' in out['both']
    assert '>12%<' in out['both'] and 'Telemetry incomplete' in out['both']
    assert '%' not in out['noLimit'] and '>Normal<' in out['noLimit']
    assert '>Offline<' in out['offline'] and '%' not in out['offline']
    assert 'Waiting for data' in out['none']


def test_native_inverter_controls_serialize_requests_and_report_failure():
    out = _run_board(r"""
      (async () => {
        let release, calls = 0;
        const messages = [];
        const card = new T.PsInverterControlsCard();
        card._config = {entities: {inverter: 'sensor.inverter'}};
        card._hass = {states: {'sensor.inverter': {state: 'online'}},
          callService: () => { calls++; return new Promise((resolve, reject) => { release = () => reject(Error('offline')); }); }};
        card._toast = text => messages.push(text);
        const click = () => card._onClick({target: {closest: () => ({dataset: {inverterAction: 'shutdown'}})}});
        await click(); const pending = click();
        await click(); await click();
        const during = calls;
        release(); await pending;
        console.log(JSON.stringify({calls, during, messages, busy: card._busy, confirm: card._confirm}));
      })();
    """)
    assert out['calls'] == out['during'] == 1
    assert out['busy'] is None and out['confirm'] is None
    assert len(out['messages']) == 1 and 'offline' in out['messages'][0]
    assert 'Request sent' not in out['messages'][0]


def test_right_now_weather_chip_summarizes_today_and_degrades():
    """Right now shows today's weather: high/low, dawn-to-dusk cloud cover and
    daylight hours. Missing forecast fields must say why, and no payload (or a
    failed one) must hide the chip rather than show an empty control."""
    out = _run_board(r"""
  const at = (h, m = 0) => { const d = new Date(); d.setUTCHours(h, m, 0, 0); return d.toISOString(); };
  const full = {
    success: true, date: new Date().toISOString().slice(0,10), source: 'weather.forecast_home', condition: 'partlycloudy',
    temperature: 27.2, temperature_unit: '°C', high: 29.4, low: 19.1, high_low_source: 'daily',
    cloud_cover_avg: 38, cloud_cover_complete: true, cloud_cover_from: at(4),
    cloud_cover_hours: Array.from({ length: 15 }, (_, i) => ({ time: at(4 + i), cloud: i === 7 ? 70 : 30 })),
    dawn: at(4, 28), sunrise: at(4, 52), sunset: at(18, 12), dusk: at(18, 37), daylight_minutes: 849,
    fetched_at: at(11, 20),
  };
  const st = (state, attributes = {}) => ({ state: String(state), attributes, last_updated: 'x' });
  const card = new T.PsNowCard();
  card._config = { entities: { soc: 'sensor.soc', battery: 'sensor.batt', mode: 'sensor.mode' } };
  const render = (wx, open = false) => {
    if (wx === undefined) T.psApiCache.delete('power_sync/weather/today');
    else T.psApiCache.set('power_sync/weather/today', { at: Date.now(), data: wx, promise: null });
    card._wxOpen = open;
    card._hass = {
      states: { 'sensor.soc': st(60), 'sensor.batt': st(-3, { unit_of_measurement: 'kW' }), 'sensor.mode': st('normal') },
      locale: { time_format: '24' }, config: {}, callApi: async () => null,
    };
    card._render();
    return card.innerHTML;
  };
  const html = {
    full: render(full), open: render(full, true),
    location: render({ ...full, display_location: '  Home & <garden>  ' }, true),
    blankLocation: render({ ...full, display_location: '  ' }, true),
    yesterday: render({...full, date:'2000-01-01'}),
    stale: render({...full, forecast_stale:true}),
    hourly: render({...full, high_low_source:'hourly'}),
    nocloud: render({ ...full, cloud_cover_avg: null, cloud_cover_hours: [], cloud_cover_complete: false }),
    partial: render({ ...full, cloud_cover_complete: false, cloud_cover_from: at(11), cloud_cover_hours: full.cloud_cover_hours.slice(7) }),
    sunOnly: render({ ...full, source: 'sun.sun', condition: null, temperature: null, high: null, low: null,
      cloud_cover_avg: null, cloud_cover_hours: [] }),
    failed: render({ success: false, error: 'boom' }),
    empty: render({ success: true, temperature: null, high: null, low: null, daylight_minutes: null }),
  };
  card._config.weather = false;
  html.optOut = render(full);
  console.log(JSON.stringify(html));
""")
    full = out["full"]
    assert 'class="wx-chip"' in full and 'aria-expanded="false"' in full
    assert 'id="ps-wx-pop" role="dialog" aria-label="Today’s weather" hidden' in full
    assert ">27°<" in full and "H <b>29°</b> L <b>19°</b>" in full
    assert '<span class="hi">29°</span><span class="sep">/</span><span class="lo">19°</span>' in full
    assert "38<small>%</small>" in full and "Dawn to dusk avg" in full
    assert "14<small>h</small> 9<small>m</small>" in full
    assert "Peak <b class=\"num\">70%</b> at <b class=\"num\">11:00</b>" in full
    assert "Partly cloudy" in full and "<code>weather.forecast_home</code>" in full
    assert 'aria-label="Daylight from 04:28 to 18:37"' in full
    assert "sunrise 04:52 · sunset 18:12" in full
    # The mode pill still renders beside the chip.
    assert 'class="now-top"' in full

    assert 'aria-expanded="true"' in out["open"]
    assert 'aria-label="Today’s weather" hidden' not in out["open"]
    assert 'class="wx-location"' not in out["open"]
    assert 'class="wx-location"' not in out["blankLocation"]
    assert '<div class="wx-location">Home &amp; &lt;garden&gt;</div>' in out["location"]
    assert '<code>weather.forecast_home</code>' in out["location"]

    assert "Not in forecast" in out["nocloud"] and "Cloud by hour" not in out["nocloud"]
    assert "Partial avg from 11:00" in out["partial"]
    assert 'class="wx-clouds-x"><span>04:00</span><span>11:30</span><span>19:00</span>' in out["partial"]
    sun_only = out["sunOnly"]
    assert "Needs a weather entity" in sun_only and "No weather forecast" in sun_only
    assert ">14 h 9 m<" in sun_only and ">daylight<" in sun_only

    assert "Retained forecast values" in out["stale"]
    assert "Available hourly forecast" in out["hourly"]
    for name in ("failed", "empty", "optOut", "yesterday"):
        assert "wx-chip" not in out[name], name


def test_today_average_labels_net_home_energy_cost_not_battery_acquisition():
    """Ticket456: free battery charging can coexist with supply-inclusive cost."""
    out = _run_board(r"""
  const card = new T.PsTodayCard();
  const state = (value, attributes = {}) => ({ state: String(value), attributes });
  card.config = { entities: {
    avgCost: 'sensor.avg', mtdAvgCost: 'sensor.mtd',
    importCost: 'sensor.cost', gridImport: 'sensor.import', netCost: 'sensor.net',
  } };
  card.hass = {
    states: {
      'sensor.avg': state(0.099, { unit_of_measurement: 'AUD/kWh' }),
      'sensor.mtd': state(1.62, { unit_of_measurement: 'AUD/kWh' }),
      'sensor.cost': state(0.01),
      'sensor.import': state(2.5, { unit_of_measurement: 'kWh' }),
      'sensor.net': state(1.35, { supply_charge: 1.34 }),
    }, config: { currency: 'AUD' }, locale: {}, callApi: async () => null,
  };
  card._render();
  console.log(JSON.stringify({ html: card.innerHTML }));
""")
    assert 'Average net energy cost' in out['html']
    assert 'Net cost per kWh used at home' in out['html']
    assert 'Average import cost' not in out['html']
    assert '9.9' in out['html']
    assert 'Month to date 162.0 c' in out['html']


def test_today_average_says_when_home_usage_data_is_incomplete():
    """Ticket #480: a blank average must explain itself; other blanks must not."""
    out = _run_board(r"""
  const render = (day, month) => {
    const card = new T.PsTodayCard();
    const state = (value, coverage) => ({ state: value, attributes: {
      unit_of_measurement: 'AUD/kWh', home_load_coverage: coverage } });
    card.config = { entities: { avgCost: 'sensor.avg', mtdAvgCost: 'sensor.mtd' } };
    card.hass = {
      states: { 'sensor.avg': state(...day), 'sensor.mtd': state(...month) },
      config: { currency: 'AUD' }, locale: {}, callApi: async () => null,
    };
    card._render();
    return card.innerHTML;
  };
  console.log(JSON.stringify({
    both: render(['unknown', 'partial'], ['unknown', 'partial']),
    month: render(['0.2', 'complete'], ['unknown', 'partial']),
    other: render(['unknown', 'complete'], ['unknown', 'complete']),
  }));
""")
    assert 'Home usage data incomplete today' in out['both']
    assert 'Month to date: home usage data incomplete' in out['both']
    assert 'incomplete today' not in out['month']
    assert 'Month to date: home usage data incomplete' in out['month']
    assert 'incomplete' not in out['other']


def test_today_average_uses_sensor_unit_not_value_magnitude():
    """Ticket467: a major-unit average of 5 or more must not be shown as cents."""
    out = _run_board(r"""
  const render = (avg, mtd, unit) => {
    const card = new T.PsTodayCard();
    const state = (value, attributes = {}) => ({ state: String(value), attributes });
    card.config = { entities: { avgCost: 'sensor.avg', mtdAvgCost: 'sensor.mtd' } };
    card.hass = {
      states: {
        'sensor.avg': state(avg, { unit_of_measurement: unit }),
        'sensor.mtd': state(mtd, { unit_of_measurement: unit }),
      }, config: { currency: 'AUD' }, locale: {}, callApi: async () => null,
    };
    card._render();
    return card.innerHTML;
  };
  console.log(JSON.stringify({
    major: render(5.3797, 3.543, 'AUD/kWh'),
    minor: render(7.6, 12.3, 'c/kWh'),
    negative: render(-0.12, -0.05, 'AUD/kWh'),
  }));
""")
    # 5.38 AUD/kWh is 538 c/kWh, never 5.4 c/kWh.
    assert '538.0<small>c/kWh</small>' in out['major']
    assert 'Month to date 354.3 c' in out['major']
    # A sensor already reporting minor units is not scaled again.
    assert '7.6<small>c/kWh</small>' in out['minor']
    assert 'Month to date 12.3 c' in out['minor']
    assert '-12.0<small>c/kWh</small>' in out['negative']


def test_today_card_shows_ev_charged_today():
    """Ticket476: Today so far lists EV charging energy when PowerSync tracks it."""
    out = _run_board(r"""
  const render = (entities, states) => {
    const card = new T.PsTodayCard();
    card.config = { entities };
    card.hass = { states, config: { currency: 'AUD' }, locale: {}, callApi: async () => null };
    card._render();
    return card.innerHTML;
  };
  const state = (value, attributes = {}) => ({ state: String(value), attributes });
  console.log(JSON.stringify({
    ev: render({ load: 'sensor.load', evCharge: 'sensor.ev' }, {
      'sensor.load': state(24.1, { unit_of_measurement: 'kWh' }),
      'sensor.ev': state(41.26, { unit_of_measurement: 'kWh' }),
    }),
    none: render({ load: 'sensor.load', evCharge: null }, {
      'sensor.load': state(24.1, { unit_of_measurement: 'kWh' }),
    }),
  }));
""")
    assert "<dt>EV charged</dt><dd>41.3 kWh</dd>" in out["ev"]
    assert out["ev"].index("Home used") < out["ev"].index("EV charged")
    assert "EV charged" not in out["none"]

    with_ev = _run_strategy(
        board_missing=False,
        extra_setup="states['sensor.power_sync_ev_energy_today'] = s(3.2, { unit_of_measurement: 'kWh' });",
    )
    assert with_ev["todayEntities"]["evCharge"] == "sensor.power_sync_ev_energy_today"
    assert _run_strategy(board_missing=False)["todayEntities"]["evCharge"] is None


@pytest.mark.parametrize("board_missing", [False, True])
@pytest.mark.parametrize("admin", [False, True])
def test_dashboard_has_one_admin_support_card(board_missing, admin):
    out = _run_strategy(board_missing, admin=admin)
    assert (out["legacySupport"] if board_missing else out["keys"].count("support")) == int(admin)
    assert "diagnostics" not in out["keys"]
    assert "ps-diagnostics-card" not in out["natives"]
    if not board_missing:
        assert ("ps-support-card" in out["natives"]) == admin


def test_advanced_battery_context_switch_discards_stale_drafts_reads_and_mutations():
    result = _run_board(r'''
(async () => {
  const Control = registry.get('power-sync-advanced-controls');
  context.crypto = {}; // HTTP Home Assistant has no crypto.randomUUID.
  const card = new Control();
  let reads = [];
  card.hass = {callApi: (method, path) => new Promise(resolve => reads.push({path, resolve}))};
  card.entryId = 'a'; card._draft.power_w = '9000';
  const oldRead = card._refresh();
  card.entryId = 'b';
  const freshDraft = card._draft.power_w === '1800';
  reads.forEach(r => r.resolve({schema_version:1, from:'a'}));
  await oldRead;
  const staleReadIgnored = !card._output && !card._limits;
  const posts = [];
  const status = {schema_version:1, control_revision:'revision', capabilities:{battery_output:{supported:true}}, operation:null};
  card.hass = {callApi: (method,path,body) => method === 'POST' ? new Promise(resolve => posts.push({body,resolve})) : Promise.resolve(path.includes('native_site_limits') ? {schema_version:0} : status)};
  card.entryId = 'a'; card._output = status;
  await card._act('target'); const oldWrite = card._act('target');
  card.entryId = 'b'; card._output = status;
  await card._act('target'); const newWrite = card._act('target');
  if (posts.length !== 2) throw Error('New site could not start its independently confirmed request');
  if (!posts.every(p => /^[A-Za-z0-9._:-]{1,80}$/.test(p.body.request_id)) || posts[0].body.request_id === posts[1].body.request_id) throw Error('Invalid or duplicate HTTP-compatible request IDs');
  posts[0].resolve({success:true}); await oldWrite;
  const newRequestStillBusy = card._busy;
  posts[1].resolve({success:true}); await newWrite;
  console.log(JSON.stringify({freshDraft,staleReadIgnored,newRequestStillBusy,entries:posts.map(p=>p.body.entry_id)}));
})().catch(e=>{console.error(e);process.exitCode=1});
''')
    assert result == {'freshDraft': True, 'staleReadIgnored': True, 'newRequestStillBusy': True, 'entries': ['a', 'b']}


def test_advanced_controls_send_zero_and_soc_without_legacy_force_or_paperwork():
    out = _run_board(r"""
      (async () => {
        const c = new (context.customElements.get('power-sync-advanced-controls'))();
        c.entryId = 'entry-one';
        const output = {schema_version:1, control_revision:'rev', capabilities:{battery_output:{supported:true,zero_hold_supported:true,target_soc_supported:true}}};
        const limits = {schema_version:1, capabilities:{writable:true}, limits:{import_limit_w:{value_w:10000},export_limit_w:{value_w:5000}}, configuration_revision:'cfg', snapshots:[]};
        const posts = [];
        c.hass = {callApi: async (method,path,body) => { if(method === 'POST') {posts.push({path,body}); return {};} return path.includes('native_site_limits') ? limits : path.includes('backup_preparation') ? {schema_version:1,capabilities:{writable:true}} : output; }};
        await c._act('refresh'); const html = c.innerHTML;
        c._draft.mode='idle'; await c._act('target'); await c._act('target');
        c._draft.mode='charge'; c._draft.target_soc='80'; await c._act('target'); await c._act('target');
        c._draft.mode='discharge'; c._draft.target_soc='40'; await c._act('target'); await c._act('target');
        c._draft.import_limit_w='12000'; await c._act('set'); await c._act('set');
        console.log(JSON.stringify({posts,html}));
      })().catch(e=>{console.error(e);process.exitCode=1});
    """)
    posts = out['posts']
    assert [p['body']['power_w'] for p in posts[:3]] == [0, -1800, 1800]
    assert 'target_soc' not in posts[0]['body']
    assert [p['body']['target_soc'] for p in posts[1:3]] == [80, 40]
    assert all(p['body']['entry_id'] == 'entry-one' for p in posts)
    assert posts[3]['body']['import_limit_w'] == 12000
    assert all('force' not in p['path'] for p in posts)
    assert 'Battery power and targets' in out['html'] and 'Advanced battery controls' in out['html'] and 'Site limits' in out['html']
    assert 'Approval document' not in out['html'] and 'Approved installation' not in out['html']


def test_advanced_battery_remembers_only_the_last_successful_target_for_the_user_and_entry():
    out = _run_board(r"""
      (async () => {
        const Control = registry.get('power-sync-advanced-controls');
        const posts = [];
        let accept = true, site = 'entry-one', targetSupported = true;
        function open(user = 'owner') {
          const card = new Control();
          card.hass = {user: {id: user}, callApi: async (method, path, body) => {
            if (method === 'POST') {
              posts.push(body);
              return {success: accept};
            }
            if (!path.startsWith('power_sync/powerwall/battery_dispatch')) return {schema_version: 0};
            return {schema_version: 1, entry_id: site, control_revision: 'rev',
              capabilities: {battery_output: {supported: true, zero_hold_supported: true, target_soc_supported: targetSupported}}};
          }};
          return card;
        }
        const card = open();
        await card._refresh();
        Object.assign(card._draft, {mode: 'charge', power_w: '2300', minutes: '45', target_soc: '85', takeover: true});
        await card._act('target');
        const beforeConfirm = posts.length;
        await card._act('target');
        accept = false;
        card._draft.minutes = '60';
        await card._act('target');
        await card._act('target');
        card._draft.minutes = '90';
        await card._act('refresh');
        const refreshKeepsEdits = card._draft.minutes === '90';
        const reopened = open();
        await reopened._refresh();
        const restored = {...reopened._draft};
        targetSupported = false;
        const limited = open();
        await limited._refresh();
        const unsupportedMode = limited._draft.mode;
        targetSupported = true;
        const postsBeforeReconfirm = posts.length;
        await reopened._act('target');
        const afterReopen = posts.length;
        accept = true;
        await reopened._act('target');
        Object.assign(reopened._draft, {mode: 'power', power_w: '-1700', target_soc: ''});
        await reopened._act('target');
        await reopened._act('target');
        const fixedPower = open();
        await fixedPower._refresh();
        const otherUser = open('guest');
        await otherUser._refresh();
        site = 'entry-two';
        await reopened._refresh();
        const otherSite = reopened._draft;
        console.log(JSON.stringify({
          beforeConfirm, postsBeforeReconfirm, afterReopen, posts, refreshKeepsEdits,
          restored, fixedPower: fixedPower._draft.power_w,
          otherUser: otherUser._draft.power_w, otherSite: otherSite.power_w,
          unsupportedMode,
        }));
      })().catch(e => {console.error(e);process.exitCode=1});
    """)
    assert out['beforeConfirm'] == 0
    assert out['postsBeforeReconfirm'] == out['afterReopen'] == 2
    assert out['refreshKeepsEdits']
    assert {k: out['restored'][k] for k in ('mode', 'power_w', 'minutes', 'target_soc', 'takeover')} == {
        'mode': 'charge', 'power_w': '2300', 'minutes': '45', 'target_soc': '85', 'takeover': False,
    }
    assert [post['power_w'] for post in out['posts']] == [-2300, -2300, -2300, -1700]
    assert [post['takeover'] for post in out['posts']] == [True, True, False, False]
    assert out['fixedPower'] == '-1700'
    assert out['unsupportedMode'] == 'power'
    assert out['otherUser'] == out['otherSite'] == '1800'


def test_advanced_battery_up_to_discharge_posts_a_capped_request_only_when_supported():
    # Ticket-172: "Discharge up to" is an extra option; Fixed power is unchanged.
    out = _run_board(r"""
      (async () => {
        const Control = registry.get('power-sync-advanced-controls');
        const posts = [];
        let upTo = true;
        function open() {
          const card = new Control();
          card.hass = {user: {id: 'owner'}, callApi: async (method, path, body) => {
            if (method === 'POST') { posts.push(body); return {success: true}; }
            if (!path.startsWith('power_sync/powerwall/battery_dispatch')) return {schema_version: 0};
            return {schema_version: 1, entry_id: 'entry-up', control_revision: 'rev',
              capabilities: {battery_output: {supported: true, zero_hold_supported: true,
                target_soc_supported: true, up_to_supported: upTo}},
              operation: posts.length ? {active: true, operation_id: 'op', phase: 'active', power_w: 2500,
                output_mode: posts[posts.length - 1].output_mode} : null};
          }};
          return card;
        }
        const card = open();
        await card._refresh();
        const offered = card.innerHTML.includes('value="up_to"');
        Object.assign(card._draft, {mode: 'up_to', power_w: '2500', minutes: '120', target_soc: '30'});
        await card._act('target'); await card._act('target');
        const label = card.innerHTML.includes('Maximum discharge power (W)');
        const status = card.innerHTML.includes('Battery target: up to 2500 W');
        Object.assign(card._draft, {mode: 'up_to', power_w: '0', target_soc: ''});
        const before = posts.length;
        await card._act('target'); await card._act('target');
        const zeroRejected = posts.length === before;
        Object.assign(card._draft, {mode: 'power', power_w: '1800', target_soc: ''});
        await card._act('target'); await card._act('target');
        const reopened = open();
        await reopened._refresh();
        posts.length = 0;
        upTo = false;
        const legacy = open();
        await legacy._refresh();
        const hidden = !legacy.innerHTML.includes('value="up_to"');
        Object.assign(legacy._draft, {mode: 'up_to', power_w: '2500', minutes: '30', target_soc: ''});
        await legacy._act('target'); await legacy._act('target');
        console.log(JSON.stringify({offered, label, status, zeroRejected, hidden,
          legacyPosts: posts.length, reopenedMode: reopened._draft.mode}));
      })().catch(e => {console.error(e);process.exitCode=1});
    """)
    assert out == {'offered': True, 'label': True, 'status': True, 'zeroRejected': True, 'hidden': True,
                   'legacyPosts': 0, 'reopenedMode': 'power'}


def test_advanced_battery_up_to_request_body_and_restore():
    out = _run_board(r"""
      (async () => {
        const Control = registry.get('power-sync-advanced-controls');
        const posts = [];
        function open() {
          const card = new Control();
          card.hass = {user: {id: 'owner'}, callApi: async (method, path, body) => {
            if (method === 'POST') { posts.push(body); return {success: true}; }
            if (!path.startsWith('power_sync/powerwall/battery_dispatch')) return {schema_version: 0};
            return {schema_version: 1, entry_id: 'entry-body', control_revision: 'rev',
              capabilities: {battery_output: {supported: true, zero_hold_supported: true,
                target_soc_supported: true, up_to_supported: true}}};
          }};
          return card;
        }
        const card = open();
        await card._refresh();
        Object.assign(card._draft, {mode: 'up_to', power_w: '2500', minutes: '120', target_soc: '30'});
        await card._act('target'); await card._act('target');
        const restored = open();
        await restored._refresh();
        console.log(JSON.stringify({posts, restored: {mode: restored._draft.mode, power_w: restored._draft.power_w,
          target_soc: restored._draft.target_soc}}));
      })().catch(e => {console.error(e);process.exitCode=1});
    """)
    body = out['posts'][0]
    assert {k: body[k] for k in ('power_w', 'duration_seconds', 'output_mode', 'target_soc')} == {
        'power_w': 2500, 'duration_seconds': 7200, 'output_mode': 'up_to', 'target_soc': 30}
    assert out['restored'] == {'mode': 'up_to', 'power_w': '2500', 'target_soc': '30'}


def test_advanced_stop_and_backup_recovery_survive_lost_acquisition_support():
    out = _run_board(r"""
      (async () => {
        const c = new (context.customElements.get('power-sync-advanced-controls'))();
        c.entryId = 'entry'; const posts=[];
        const o={schema_version:1,control_revision:'changed',capabilities:{battery_output:{supported:false}},operation:{active:true,operation_id:'owned',phase:'recovery_required',power_w:0}};
        c.hass={callApi:async(method,path,body)=>{if(method==='POST'){posts.push({path,body});return{};}return path.includes('backup_preparation')?{schema_version:1,capabilities:{writable:false},recovery_required:true,operation:{phase:'prepared',active:true,ends_at:1800000000,can_cancel:false}}:path.includes('native_site_limits')?null:o;}};
        await c._act('refresh'); const html=c.innerHTML;
        await c._act('stop'); await c._act('stop');
        await c._act('backup_reconcile'); await c._act('backup_reconcile');
        console.log(JSON.stringify({html,posts}));
      })().catch(e=>{console.error(e);process.exitCode=1});
    """)
    assert 'Stop this battery target' in out['html']
    assert 'Check backup status' in out['html']
    assert out['posts'][0]['body']['operation_id'] == 'owned'
    assert out['posts'][0]['path'].endswith('battery_dispatch/stop')
    assert out['posts'][1]['body']['operation'] == 'reconcile'


def test_zero_idle_status_does_not_claim_charging_or_change_legacy_max():
    out = _run_board(r"""console.log(JSON.stringify({
      idle: T.psBatteryControl({state:'force_charge',attributes:{control_source:'optimizer',battery_control_mode:'idle'}}),
      max: T.psBatteryControl({state:'force_charge',attributes:{control_source:'user'}})
    }));""")
    assert out['idle']['message'] == 'Idle requested by the optimiser.'
    assert out['max']['message'] == 'Charge requested manually.'


def test_advanced_sections_and_confirmation_survive_independent_refreshes():
    out = _run_board(r'''
(async () => {
  const c = new (registry.get('power-sync-advanced-controls'))();
  let markup = '', sections = [], waiting = null, rejectLimits = false;
  Object.defineProperty(c, 'innerHTML', {get:()=>markup, set:value=>{markup=value; sections=[...value.matchAll(/data-advanced-section="([^"]+)"/g)].map(m=>({dataset:{advancedSection:m[1]},open:false}));}});
  c.querySelectorAll=()=>sections;
  c.querySelector=selector=>sections.find(n=>selector.includes('"'+n.dataset.advancedSection+'"'));
  c.entryId='entry';
  const output={schema_version:1,control_revision:'rev',capabilities:{battery_output:{supported:true,zero_hold_supported:true,target_soc_supported:true,max_power_w:10000}}};
  const limits={schema_version:1,configuration_revision:'cfg',capabilities:{readable:true,writable:true},limits:{import_limit_w:{value_w:12000},export_limit_w:{value_w:5000}},snapshots:[]};
  c.hass={callApi:async(method,path,body)=>{
    if(method==='POST')return {success:false,error:'unconfirmed_gateway_write'};
    if(path.includes('battery_dispatch'))return output;
    if(path.includes('native_site_limits')){if(rejectLimits)throw Error('gateway_offline');return limits;}
    if(waiting)return await waiting;
    return {schema_version:1,capabilities:{writable:true}};
  }};
  await c._act('refresh'); sections.forEach(n=>n.open=true); c._draft.export_limit_w='2000';
  await c._act('set'); const confirmed=c._confirm==='set'&&sections.every(n=>n.open);
  let release; waiting=new Promise(resolve=>release=resolve);
  const read=c._refresh(); for(let i=0;i<15;i++)await Promise.resolve();
  const independent=c._output===output&&c._loading.size===1&&markup.includes('Battery power and targets');
  const stable=c._confirm==='set'&&sections.every(n=>n.open)&&c._draft.export_limit_w==='2000';
  release({schema_version:1,capabilities:{writable:true}});await read;waiting=null;
  await c._act('set');const unconfirmed=c._message.includes('unconfirmed_gateway_write')&&!c._message.includes('Control updated');
  rejectLimits=true;await c._refresh();const retained=c._limits===limits&&markup.includes('gateway_offline')&&c._draft.export_limit_w==='2000';
  console.log(JSON.stringify({confirmed,independent,stable,unconfirmed,retained,advancedBeforeLimits:markup.indexOf('Advanced battery controls')<markup.indexOf('Site limits'), collapsedEditor:!markup.includes('data-advanced-section="battery" open'), flatGroups:!markup.includes('>More controls<')}));
})().catch(e=>{console.error(e);process.exitCode=1});
''')
    assert all(out.values()), out


def test_advanced_target_refusal_shows_the_backend_reason():
    """Ticket 172: HA's callApi rejects a 400 with {error, status_code, body}, not an Error."""
    out = _run_board(r'''
(async () => {
  const c=new (registry.get('power-sync-advanced-controls'))();c.entryId='entry';
  const reason='Fixed battery output stopped: Fixed battery output would exceed the site import limit';
  const output={schema_version:1,control_revision:'rev',capabilities:{battery_output:{supported:true,zero_hold_supported:true,target_soc_supported:true,max_power_w:10000}}};
  c.hass={callApi:async(method,path)=>{
    if(method==='POST')throw {error:'Response error: 400',status_code:400,body:{success:false,error:'battery_output_failed',message:reason}};
    if(path.includes('battery_dispatch'))return output;
    if(path.includes('native_site_limits'))throw {error:'Response error: 409',status_code:409,body:{success:false,error:'Native site limits are unavailable'}};
    return {schema_version:1,capabilities:{writable:true}};
  }};
  await c._act('refresh');
  Object.assign(c._draft,{mode:'charge',power_w:'4000',minutes:'60',target_soc:'80'});
  await c._act('target');await c._act('target');
  console.log(JSON.stringify({message:c._message,limitsError:c._errors.native_site_limits}));
})().catch(e=>{console.error(e);process.exitCode=1});
''')
    assert out["message"].startswith("Fixed battery output stopped: Fixed battery output would exceed the site import limit.")
    assert "Request unconfirmed" not in out["message"]
    assert out["limitsError"] == "Native site limits are unavailable"


def test_gateway_confirmation_result_shows_beside_its_button():
    """Ticket 244: a refused confirmation looked like a button that did nothing."""
    out = _run_board(r'''
(async () => {
  const c=new (registry.get('power-sync-advanced-controls'))();c.entryId='entry';
  let markup='';Object.defineProperty(c,'innerHTML',{get:()=>markup,set:v=>{markup=v;}});
  let blocked='force_charge_active',changed=true;
  c.hass={callApi:async(method,path)=>{
    if(method==='POST'){
      if(blocked)throw {error:'Response error: 409',status_code:409,body:{success:false,error:blocked,message:'force charge active'}};
      changed=false;return {success:true};
    }
    if(path.includes('battery_dispatch'))return {schema_version:1,capabilities:{battery_output:{supported:false}}};
    if(path.includes('native_site_limits'))return {schema_version:1,configuration_revision:'cfg',approval_revision:'a',snapshots:[],
      limits:{import_limit_w:{value_w:14000},export_limit_w:{value_w:5000}},
      capabilities:{readable:true,writable:!changed,block_reason:changed?'pairing_changed':null,identity_rebaseline_required:changed,rebaseline_block_reason:changed?blocked:null}};
    return {schema_version:1,capabilities:{writable:true}};
  }};
  const beside=text=>markup.split(text).length===2&&markup.indexOf(text)<markup.indexOf('data-advanced-field="import_limit_w"');
  await c._act('refresh');
  const reason=beside('Cannot confirm yet: A force-charge control is active.')&&markup.includes('0 W grid import and export');
  await c._act('rebaseline');const prompt=beside('Tap the same button again to confirm.');
  await c._act('rebaseline');const refused=beside('until it finishes. Refresh state before another request.')&&markup.includes('Confirm new gateway');
  blocked=null;await c._act('refresh');await c._act('rebaseline');await c._act('rebaseline');
  const done=beside('New gateway confirmed.')&&!markup.includes('Confirm new gateway');
  console.log(JSON.stringify({reason,prompt,refused,done}));
})().catch(e=>{console.error(e);process.exitCode=1});
''')
    assert all(out.values()), out


def test_site_limits_can_be_removed_only_after_an_explicit_warning():
    """Ticket 244: clear a gateway site limit from the dashboard."""
    out = _run_board(r'''
(async () => {
  const c=new (registry.get('power-sync-advanced-controls'))();c.entryId='entry';
  const posts=[];let cleared=false,supported=true,snapshots=[];
  c.hass={callApi:async(method,path,body)=>{
    if(method==='POST'){posts.push(body);cleared=true;return {success:true};}
    if(path.includes('battery_dispatch'))return {schema_version:1,capabilities:{battery_output:{supported:false}}};
    if(path.includes('native_site_limits'))return {schema_version:1,configuration_revision:'cfg',approval_revision:'a',snapshots,
      limits:{import_limit_w:{value_w:14000,unlimited:false},export_limit_w:{value_w:cleared?null:5000,unlimited:cleared}},
      capabilities:{readable:true,writable:true,unlimited_supported:supported}};
    return {schema_version:1,capabilities:{writable:true}};
  }};
  await c._act('refresh');
  const offered=c.innerHTML.includes('Remove import limit')&&c.innerHTML.includes('Remove export limit')&&c.innerHTML.includes('export 5000 W');
  c._draft.clear_export_limit=true;c._draft.export_limit_w='6000';await c._act('set');
  const mixed=c._message.includes('not both')&&posts.length===0;
  c._draft.export_limit_w='';await c._act('set');
  const warned=c._message.includes('removes the export limit')&&c._message.includes('network approval')&&posts.length===0;
  await c._act('set');
  const sent=posts.length===1&&posts[0].clear_export_limit===true&&!('export_limit_w' in posts[0])&&!('clear_import_limit' in posts[0]);
  const shown=c.innerHTML.includes('export no limit')&&c.innerHTML.includes('import 14000 W')&&c._draft.clear_export_limit===false;
  // Snapshots saved before this option have only the raw gateway value.
  snapshots=[{snapshot_id:'s1',baseline:{export_limit_w:{present:true,raw:-1000000000,value_w:null}}}];
  await c._act('refresh');await c._act('restore:s1');const restoreWarned=c._message.includes('removes the export limit');
  snapshots=[{snapshot_id:'s2',baseline:{export_limit_w:{present:true,raw:-5,value_w:5000}}}];
  await c._act('refresh');await c._act('restore:s2');const restorePlain=c._message==='Tap the same button again to confirm.'&&posts.length===1;
  supported=false;await c._act('refresh');const hidden=!c.innerHTML.includes('Remove export limit');
  console.log(JSON.stringify({offered,mixed,warned,sent,shown,restoreWarned,restorePlain,hidden}));
})().catch(e=>{console.error(e);process.exitCode=1});
''')
    assert all(out.values()), out


def test_advanced_controls_start_independent_reads_once_per_entry_on_connection():
    out = _run_board(r'''
(async () => {
  const c=new (registry.get('power-sync-advanced-controls'))();const reads=[];
  c.entryId='a';c.isConnected=true;
  const hass={callApi:async(method,path)=>{reads.push(path);return path.includes('native_site_limits')?{schema_version:1,capabilities:{writable:true},limits:{import_limit_w:{value_w:12000},export_limit_w:{value_w:5000}},snapshots:[]}:path.includes('battery_dispatch')?{schema_version:1,capabilities:{battery_output:{supported:true}}}:{schema_version:1,capabilities:{writable:true}};}};
  c.hass=hass;c.hass=hass;c.connectedCallback();
  for(let i=0;i<15;i++)await Promise.resolve();
  const initial=reads.length;c.entryId='b';
  for(let i=0;i<15;i++)await Promise.resolve();
  console.log(JSON.stringify({initial,total:reads.length,selected:reads.slice(3).every(p=>p.includes('entry_id=b'))}));
})().catch(e=>{console.error(e);process.exitCode=1});
''')
    assert out == {"initial": 3, "total": 6, "selected": True}


def test_advanced_dashboard_controls_require_a_tesla_local_capability_entity():
    assert _run_strategy(board_missing=False)["controlsAdvanced"] is False
    script = _strategy_script(False).replace("  const hass = {", "  states['binary_sensor.power_sync_powerwall_local_paired'] = s('off');\n  const hass = {")
    result = subprocess.run(["node", "-e", script, str(STRATEGY_PATH)], check=True, capture_output=True, text=True)
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["controlsAdvanced"] is True, "Unpaired Tesla still gets setup feedback, other brands do not get Tesla-only controls"


def test_plan_renders_battery_efficiency_from_the_coordinator_api(opt_module, clock):
    from test_battery_efficiency_learning import _record_cycle
    from test_current_export_reserve_decision import _controller, _prepare_api

    coordinator, _, _, _ = _controller(opt_module)
    _prepare_api(opt_module, coordinator)
    coordinator._is_in_demand_window_at = lambda timestamp: False
    now = clock.now
    learner = opt_module.BatteryEfficiencyLearner()
    coordinator._battery_efficiency_learner = learner
    coordinator._last_published_optimizer_parameters = learner.resolved_parameters(now=now)
    payloads = {"cold": coordinator.get_api_data()}

    for index in range(10):
        _record_cycle(learner, now - timedelta(days=10 - index))
    next_parameters = learner.resolved_parameters(now=now)
    coordinator._last_resolved_optimizer_parameters = next_parameters
    payloads["pending"] = coordinator.get_api_data()
    coordinator._last_published_optimizer_parameters = next_parameters
    payloads["learned"] = coordinator.get_api_data()

    result = _run_board(f"const payloads = {json.dumps(payloads)};" + r"""
  (async () => {
    const result = {};
    for (const [name, data] of Object.entries(payloads)) {
      T.psApiCache.clear();
      const card = new T.PsPlanCard();
      card._config = {entities: {}};
      card._hass = {states: {}, config: {}, locale: {}, callApi: async (method, path) => {
        if (method !== 'GET' || path !== 'power_sync/optimization') throw new Error(path);
        return data;
      }};
      card._loadHistory = () => {};
      card._invalidate = () => {};
      card.querySelector = () => ({addEventListener() {}});
      card._render();
      await T.psApiCache.get('power_sync/optimization').promise;
      card._render();
      result[name] = card.innerHTML.match(/<p class="hint">([^<]*round-trip[^<]*)<\/p>/)?.[1];
    }
    console.log(JSON.stringify(result));
  })();
""")

    assert "This plan assumes 84.6% battery round-trip efficiency" in result["cold"]
    assert "No measured estimate yet" in result["cold"]
    assert "This plan assumes 84.6% battery round-trip efficiency" in result["pending"]
    measured = f"{next_parameters.battery_efficiency_candidate_rte:.1%}"
    assert f"Measured round-trip estimate is {measured}" in result["pending"]
    assert "10 valid cycles over 10 days" in result["pending"]
    confidence = f"{next_parameters.battery_efficiency_confidence:.0%}"
    assert f"{confidence} learning confidence" in result["pending"]
    expected = f"{next_parameters.physical_round_trip_efficiency:.1%}"
    assert f"This plan uses {expected} battery round-trip efficiency" in result["learned"]


def test_plan_history_selects_charge_level_and_prices_at_the_requested_time():
    out = _run_board(r"""
  const now = Date.now(), base = now - 2 * 3600000;
  const midnight = new Date(new Date().getFullYear(), new Date().getMonth(), new Date().getDate()).getTime();
  const card = new T.PsPlanCard();
  card._config = { entities: { soc: 'sensor.soc', importPrice: 'sensor.price' } };
  card._hass = { states: { 'sensor.soc': {state:'80',attributes:{}}, 'sensor.price': {attributes:{unit_of_measurement:'c/kWh'}} } };
  card._hist = { 'sensor.soc': [[base,65],[base+300000,0],[base+600000,NaN],[base+900000,40]],
    'sensor.price': [[base,25],[base+300000,0],[base+600000,-5],[base+900000,35]] };
  const model = card._buildModel({schedule:{}});
  const at = offset => (base + offset + 60000 - midnight) / 3600000;
  console.log(JSON.stringify({soc:[0,300000,600000,900000].map(t=>model.soc(at(t))),
    prices:[0,300000,600000,900000].map(t=>model.imp(at(t)))}));
""")
    assert out == {"soc": [65, 0, None, 40], "prices": [25, 0, -5, 35]}


def test_ev_panel_poll_does_not_skip_a_tick_after_a_slow_response():
    script = (
        "const fs = require('fs'); const vm = require('vm');"
        + BROWSER_STUBS
        + f"const strategy = {json.dumps(str(STRATEGY_PATH))};"
        + r"""
    (async () => {
      let now = 1000;
      let tick;
      context.Date = class extends Date { static now() { return now; } };
      let delay;
      context.window.setInterval = context.window.setTimeout = (callback, ms) => {
        tick = callback;
        delay = ms;
        return 1;
      };
      vm.createContext(context);
      vm.runInContext(fs.readFileSync(strategy, 'utf8'), context);
      const Panel = vm.runInContext('PowerSyncEVPanel', context);
      const panel = new Panel();
      panel._hass = {callApi() {}};
      panel._scheduleRender = () => {};
      panel._syncSelectedLoadpoint = () => {};
      const starts = [];
      let finish;
      panel._fetchBundle = () => {
        starts.push(now);
        return new Promise(resolve => { finish = resolve; });
      };

      panel.connectedCallback();
      now = 1250;
      finish({status: {loadpoints: []}});
      await new Promise(resolve => setImmediate(resolve));
      const firstCompletedAt = panel._lastFetch;
      now = 30999;
      tick();
      const earlyRetryDelay = delay;
      now = 31000;
      tick();
      tick();
      console.log(JSON.stringify({starts, firstCompletedAt, earlyRetryDelay}));
    })().catch(error => { console.error(error); process.exit(1); });
"""
    )

    assert _run(script) == {
        "starts": [1000, 31000],
        "firstCompletedAt": 1250,
        "earlyRetryDelay": 1,
    }


def test_ev_panel_setting_forms_patch_and_confirm_selected_vehicle():
    result = _run(
        "const fs = require('node:fs'); const vm = require('node:vm');"
        + BROWSER_STUBS
        + f"const strategy = {json.dumps(str(STRATEGY_PATH))};"
        + r"""
        context.CSS = {escape: x => x};
        vm.createContext(context);
        vm.runInContext(fs.readFileSync(strategy, 'utf8'), context);
        const Panel = vm.runInContext('PowerSyncEVPanel', context);
        const assert = require('node:assert/strict');
        const copy = x => JSON.parse(JSON.stringify(x));
        const tick = () => new Promise(resolve => setImmediate(resolve));
        const api = vm.runInContext('EV_PANEL_PATHS', context);
        function input(dataset, type, value, step) {
          return {dataset, type, value, step, validity: {}, listeners: {}, closest: () => null, focus() {},
            addEventListener(name, fn) { this.listeners[name] = fn; },
            edit(next) { this.value = next; this.listeners.input({target: this}); },
            click() { return this.listeners.click({currentTarget: this}); }};
        }
        function makePanel() {
          const panel = new Panel();
          // HA also returns derived legacy keys (priority) for older apps; the editor never writes them.
          const car = {vehicle_id:'generic_ev', shared_charger_profile_id:'car-a', enabled:false, target_soc:80,
            departure_times:{'0':'07:00'}, max_grid_price_cents:0, charge_from:'cheapest', home_battery_floor:0,
            grid_after_floor:false, must_reach_by_departure:false, auto_apply_suggestions:true, priority:'cost_optimized'};
          const price = {enabled:false, recovery_soc:30, recovery_price_cents:12.5, opportunity_price_cents:3};
          const shared = {available:true, enabled:true, selection_allowed:true, selected_vehicle_id:'car-a',
            profiles:[{id:'car-a',name:'A',soc_entity:'sensor.a',battery_capacity_kwh:50}]};
          const data = {priceSettings:price, autoSettings:{generic_ev:car}, autoStatus:{settings:{generic_ev:car}},sharedCharger:shared};
          panel._data = copy(data);
          panel._scheduleRender = () => {};
          panel._loadData = async () => {};
          const writes = [], reads = [], controls = [];
          const p = {panel, price, car, shared, writes, reads, controls, stale:false, wrongAck:false, offline:false, wrongRead:false};
          panel._hass = {callApi: async (verb,path,payload) => {
            if (verb === 'GET') {
              reads.push(path);
              if (writes.length && p.offline) throw new Error('offline');
              if (path === api.price) return {success:true,settings:p.stale && writes.length ? data.priceSettings : copy(p.price)};
              if (path === api.autoSettings) return {success:true,settings:{generic_ev:{...copy(p.car), ...(p.wrongRead && writes.length ? {shared_charger_profile_id:'car-b'} : {})}}};
              if (path === api.sharedCharger) return {success:true,shared_charger:copy(p.shared)};
            }
            assert.equal(verb, 'POST');
            writes.push([path,copy(payload)]);
            if (p.hold) await p.hold;
            if (path === api.price) {
              p.price = {...p.price,...payload};
              return {success:true,settings:p.wrongAck ? {} : copy(p.price)};
            }
            if ([api.autoSettings,api.autoToggle].includes(path)) {
              const {expected_settings,...update}=payload;
              if (p.conflict) throw {status_code:409,body:{success:false,code:'settings_conflict',field:'departure_times',error:'Departure times changed. Reload and retry.'}};
              p.car={...p.car,...update};
              return path === api.autoToggle ? {success:true,...copy(p.car)} : {success:true,settings:copy(p.car)};
            }
            if (path === api.sharedCharger) {
              if (payload.operation === 'save') {
                const id=payload.vehicle_id ?? 'new-id';
                const profile={id,name:payload.name,soc_entity:payload.soc_entity,battery_capacity_kwh:payload.battery_capacity_kwh};
                p.shared.profiles=[...p.shared.profiles.filter(x=>x.id!==id),profile];
              } else if (payload.operation === 'select') p.shared.selected_vehicle_id=payload.vehicle_id;
              else p.shared.profiles=p.shared.profiles.filter(x=>x.id!==payload.vehicle_id);
              return {success:true,shared_charger:copy(p.shared)};
            }
            throw Error('Unexpected route ' + path);
          }};
          panel.shadowRoot.querySelectorAll = selector => {
            if (selector.includes(', ')) return controls.filter(i => i.type !== 'button');
            if (selector.startsWith('[data-setting^=')) return controls.filter(i => i.dataset.setting?.startsWith('price:'));
            if (selector.startsWith('[data-smart-input=')) return controls.filter(i => i.dataset.smartInput === 'generic_ev');
            const buttonFields = {'[data-save-mode]':'saveMode','[data-smart-save]':'smartSave','[data-smart-toggle]':'smartToggle'};
            return controls.filter(i=>Object.hasOwn(i.dataset,buttonFields[selector]));
          };
          panel.shadowRoot.querySelector = () => null;
          p.bind = () => { panel._bindSettingDrafts(); panel._attachEvents(); };
          return p;
        }
        (async () => {
          for (const scenario of ['ok','blank','fractional-soc','stale','wrongAck','offline','conflict','new-edit']) {
            const p=makePanel();
            const price=input({setting:'price:recovery_price_cents'}, 'number', '12.5','0.1');
            const soc=input({setting:'price:recovery_soc'}, 'number', '30','1');
            const button=input({saveMode:'price'},'button');
            p.controls.push(price,soc,button); p.bind();
            if (scenario === 'fractional-soc') soc.edit('25.9');
            else price.edit(scenario === 'blank' ? '' : '-2.125');
            if (scenario === 'conflict') p.price.recovery_price_cents=11;
            p.price.opportunity_price_cents=8;
            if (['stale','wrongAck','offline'].includes(scenario)) p[scenario]=true;
            let finish;
            if (scenario === 'new-edit') p.hold=new Promise(done=>{finish=done;});
            button.click(); await tick();
            if (finish) {
              assert.equal(p.panel._savingKey,'mode:price');
              price.edit('-3'); finish(); await tick();
              const draft=[...p.panel._settingDrafts.values()][0];
              assert.equal(draft.value,'-3');
              assert.equal(draft.opened.recovery_price_cents,-2.125);
              continue;
            }
            if (['blank','fractional-soc','conflict'].includes(scenario)) assert.equal(p.writes.length,0);
            else assert.deepEqual(p.writes[0], [api.price,{recovery_price_cents:-2.125}]);
            if (scenario === 'ok') {
              assert.equal(p.price.opportunity_price_cents,8);
              assert.equal(p.panel._settingDrafts.size,0);
              assert.match(p.panel._notice.message,/Price Level saved and confirmed by Home Assistant: recovery_price_cents/);
            } else {
              assert.equal(p.panel._notice.type,'error');
              assert.equal(p.panel._settingDrafts.size,1);
            }
          }
          for (const raw of ['0','0.0875']) {
            const p=makePanel(), field=input({setting:'price:recovery_price_cents'},'number','12.5','any');
            p.controls.push(field); p.bind(); field.edit(raw);
            assert.equal(await p.panel._saveMode('price'),true);
            assert.deepEqual(p.writes[0][1],{recovery_price_cents:Number(raw)});
          }
          const p=makePanel();
          const target=input({smartInput:'generic_ev',smartField:'target_soc'},'number','80','1');
          const departure=input({smartInput:'generic_ev',smartField:'departure_times',departureDay:'0'},'time','07:00');
          const save=input({smartSave:'generic_ev',vehicleName:'A'},'button');
          const toggle=input({smartToggle:'generic_ev',enabled:'true'},'button');
          p.controls.push(target,departure,save,toggle); p.bind();
          target.edit('92'); save.click(); await tick();
          assert.deepEqual(p.writes[0],[api.autoSettings,{vehicle_id:'generic_ev',target_soc:92,shared_charger_profile_id:'car-a'}]);
          departure.edit('06:30'); p.car.departure_times['1']='08:00'; save.click(); await tick();
          assert.deepEqual(p.writes[1][1],{vehicle_id:'generic_ev',departure_times:{'0':'06:30','1':'08:00'},shared_charger_profile_id:'car-a'});
          toggle.click(); await tick();
          assert.deepEqual(p.writes[2],[api.autoToggle,{vehicle_id:'generic_ev',enabled:true,shared_charger_profile_id:'car-a'}]);
          // Only the edited day is merged into the latest map.
          const current=copy(p.car);
          p.car.departure_times['2']='09:00';
          assert.equal(await p.panel._writeSmartSettings('generic_ev',current,{departure_times:{...current.departure_times,'3':'10:00'}}),true);
          assert.deepEqual(p.writes[3][1].departure_times,{'0':'06:30','1':'08:00','2':'09:00','3':'10:00'});
          for (const mode of ['conflict','changed-before','changed-after','wrong-vehicle','not-finite']) {
            const p=makePanel(), opened=copy(p.car);
            if (mode==='conflict') p.car.target_soc=55;
            if (mode==='changed-before') p.car.shared_charger_profile_id='new';
            if (mode==='changed-after') p.wrongRead=true;
            if (mode==='wrong-vehicle') opened.vehicle_id='another';
            const change=mode==='not-finite' ? {max_grid_price_cents:NaN} : {target_soc:70};
            assert.equal(await p.panel._writeSmartSettings('generic_ev',opened,change),false);
            assert.equal(p.writes.length,mode==='changed-after'?1:0);
          }
          // The HA poll can finish between painting A's button and dispatching its click.
          const race=makePanel();
          const staleButton=input({smartToggle:'generic_ev',enabled:'true'},'button');
          race.controls.push(staleButton); race.bind();
          race.car.shared_charger_profile_id='car-b';
          race.panel._data.autoSettings.generic_ev=copy(race.car);
          staleButton.click(); await tick();
          assert.deepEqual(race.writes,[]);
          assert.equal(race.panel._notice.type,'warn');
          assert.match(race.panel._notice.message,/different car was selected/);
          const guarded = makePanel();
          guarded.car.settings_precondition_supported=true;
          guarded.car.departure_times['2']='09:00';
          const opened=copy(guarded.car);
          guarded.car.departure_times['1']='08:15';
          assert.equal(await guarded.panel._writeSmartSettings('generic_ev',opened,{departure_times:{...opened.departure_times,'3':'10:00'}}),true);
          assert.deepEqual(guarded.writes[0][1].expected_settings,{departure_times:{'0':'07:00','1':'08:15','2':'09:00'}});
          assert.deepEqual(guarded.writes[0][1].departure_times,{'0':'07:00','1':'08:15','2':'09:00','3':'10:00'});
          guarded.conflict=true;
          assert.equal(await guarded.panel._writeSmartSettings('generic_ev',copy(guarded.car),{departure_times:{'4':'06:00'}}),false);
          assert.equal(guarded.writes.length,2);
          assert.match(guarded.panel._notice.message,/Departure times changed/);
          assert.equal(guarded.panel._notice.type,'error');
          guarded.conflict=false;
          assert.equal(await guarded.panel._writeSmartSettings('generic_ev',copy(guarded.car),{enabled:true},{toggle:true}),true);
          assert.deepEqual(guarded.writes[2][1].expected_settings,{enabled:false});
          const unshared = makePanel();
          unshared.panel._data.sharedCharger.enabled=false;
          unshared.car.shared_charger_profile_id=null;
          assert.equal(await unshared.panel._writeSmartSettings('generic_ev',copy(unshared.car),{target_soc:75}),true);
          assert.deepEqual(unshared.writes[0][1],{vehicle_id:'generic_ev',target_soc:75,shared_charger_profile_id:null});
          for (const setting of [{target_soc:0},{target_soc:44.5},{enabled:'false'},{departure_times:{'0':'25:00'}},
               {departure_times:{'8':'07:00'}}, {departure_times:{'0':false}}, {home_battery_floor:101}, {home_battery_floor:-1},
               {charge_from:'custom'}, {max_grid_price_cents:Infinity}, {grid_after_floor:1}, {must_reach_by_departure:'true'},
               {priority:'time_critical'}, {vehicle_id:'other'}]) {
            const p=makePanel();
            assert.equal(await p.panel._writeSmartSettings('generic_ev',copy(p.car),setting),false);
            assert.deepEqual(p.writes,[]);
          }
          for (const scenario of ['clear','fraction','wrong-car','mismatch']) {
            const p=makePanel();
            const base={vehicle_id:'ocpp_1',battery_capacity_kwh:null,charger_fallback_battery_capacity_kwh:65,effective_battery_capacity_kwh:65};
            p.panel._data.vehicleConfigs=[base];
            const input={value:'60.125'};
            p.panel.shadowRoot.querySelector=()=>input;
            let saved;
            p.panel._hass.callApi=async(method,path,payload)=>{
              assert.equal(path, api.vehicleConfig);
              if(method==='GET') return {success:true,configs:[scenario==='mismatch'?base:(saved??base)]};
              saved={...base,charger_fallback_battery_capacity_kwh:payload.battery_capacity_kwh,effective_battery_capacity_kwh:payload.battery_capacity_kwh??80};
              return {success:true,config:scenario==='wrong-car'?{...saved,vehicle_id:'wrong'}:saved};
            };
            assert.equal(await p.panel._saveVehicleCapacity('ocpp_1',scenario==='clear'),['clear','fraction'].includes(scenario));
            assert.equal(saved.charger_fallback_battery_capacity_kwh,scenario==='clear'?null:60.125);
          }
          for (const [id, ok] of [['geely_dev',true],['ocpp_new',false]]) {
            // A discovered provider car's first save creates its profile.
            const p=makePanel();
            p.panel._data.vehicleConfigs=[];
            const input={value:'60.2'};
            p.panel.shadowRoot.querySelector=()=>input;
            let saved;
            p.panel._hass.callApi=async(method,path,payload)=>{
              if(method==='GET') return {success:true,configs:saved?[saved]:[]};
              saved={vehicle_id:id,battery_capacity_kwh:payload.battery_capacity_kwh,effective_battery_capacity_kwh:payload.battery_capacity_kwh};
              return {success:true,config:saved};
            };
            assert.equal(await p.panel._saveVehicleCapacity(id,false),ok);
            assert.equal(saved?.battery_capacity_kwh,ok?60.2:undefined);
          }
          const d=makePanel();
          const targetField=()=>({smartInput:'generic_ev',smartField:'target_soc'});
          const a=input(targetField(),'number','80');
          d.controls.push(a); d.bind(); a.edit('91');
          d.controls.length=0;
          const again=input(targetField(),'number','80');
          d.controls.push(again); d.bind(); assert.equal(again.value,'91');
          d.panel._data.autoSettings.generic_ev.shared_charger_profile_id='car-b';
          const other=input(targetField(),'number','65');
          d.controls.splice(0,1,other); d.bind(); assert.equal(other.value,'65');
          const s=makePanel();
          const create={operation:'save',vehicle_id:null,name:'B',soc_entity:'sensor.b',battery_capacity_kwh:55.5};
          s.offline=true;
          assert.equal(await s.panel._runCommand('shared:save',api.sharedCharger,create,'Saved'),false);
          s.offline=false;
          assert.equal(await s.panel._runCommand('shared:save',api.sharedCharger,create,'Saved'),true);
          assert.equal(s.writes.length,1);
          console.log(JSON.stringify({ok:true}));
        })().catch(err=>{console.error(err);process.exit(1);});
        """
    )
    assert result == {"ok": True}


_SMART_EDITOR_SETUP = r"""
        // Monday 22:00 in Brisbane.
        const RealDate = Date;
        class FixedDate extends RealDate {
          constructor(...args) { if (args.length) super(...args); else super('2026-11-23T12:00:00Z'); }
          static now() { return RealDate.parse('2026-11-23T12:00:00Z'); }
        }
        context.Date = FixedDate;
        context.CSS = {escape: x => x};
        context.setImmediate = setImmediate;
        vm.createContext(context);
        vm.runInContext(fs.readFileSync(strategy, 'utf8'), context);
        const Panel = vm.runInContext('PowerSyncEVPanel', context);
        const assert = require('node:assert/strict');
        const copy = x => JSON.parse(JSON.stringify(x));
        const tick = () => new Promise(resolve => setImmediate(resolve));
        const hassConfig = {currency: 'AUD', time_zone: 'Australia/Brisbane'};
"""


def test_ev_smart_schedule_editor_sends_only_canonical_fields_that_apply():
    """One Save writes the edited canonical settings the Charge from choice uses.

    Edits to a part the chosen Charge from hides (home battery floor for
    Cheapest, grid price when the grid is never used) are discarded instead of
    sent, so they cannot block or surprise a save. Legacy keys HA still returns
    for older apps are never written. A different shared-charger car selected
    mid-edit discards the stale draft instead of writing it to that car.
    """
    result = _run(
        "const fs = require('node:fs'); const vm = require('node:vm');"
        + BROWSER_STUBS
        + f"const strategy = {json.dumps(str(STRATEGY_PATH))};"
        + _SMART_EDITOR_SETUP
        + r"""
        const baseCar = () => ({
          vehicle_id: 'generic_ev', shared_charger_profile_id: 'car-a', settings_precondition_supported: true,
          enabled: true, charge_from: 'solar_battery', target_soc: 80, departure_times: {'1': '07:00', '5': '09:00'},
          max_grid_price_cents: 25, home_battery_floor: 30, grid_after_floor: false, must_reach_by_departure: false,
          auto_apply_suggestions: true,
          // Derived legacy keys HA still returns for older apps.
          charge_source: 'solar_battery', priority: 'cost_optimized', limit_grid_import: true, consume_battery_level: 30,
          departure_time: '07:00', departure_priorities: {},
        });
        function control(dataset, type, value, validity = {}) {
          return {dataset, type, value, checked: value === true, validity, listeners: {}, closest: () => null, focus() {},
            addEventListener(name, fn) { this.listeners[name] = fn; },
            edit(next) { if (type === 'checkbox') this.checked = next; else this.value = next; this.listeners.input({target: this}); },
            click() { return this.listeners.click({currentTarget: this}); }};
        }
        function makePanel(car = baseCar()) {
          const panel = new Panel();
          const p = {panel, car, writes: [], loads: 0, conflict: null, reject: null, forms: []};
          panel._data = {autoSettings: {generic_ev: copy(car)}, autoStatus: {settings: {generic_ev: copy(car)}},
            sharedCharger: {available: true, enabled: true, selected_vehicle_id: 'car-a', profiles: []}};
          panel._scheduleRender = () => {};
          panel._loadData = async () => { p.loads += 1; };
          panel._hass = {config: hassConfig, callApi: async (verb, path, payload) => {
            if (verb === 'GET') return {success: true, settings: {generic_ev: copy(p.car)}};
            p.writes.push([path, copy(payload)]);
            if (p.conflict) throw {status_code: 409, body: {success: false, ...p.conflict}};
            if (p.reject) throw {status_code: 400, body: {success: false, error: p.reject, field: 'target_soc'}};
            const {expected_settings, ...update} = payload;
            p.car = {...p.car, ...update};
            return {success: true, settings: copy(p.car)};
          }};
          const controls = [];
          p.controls = controls;
          panel.shadowRoot.querySelectorAll = selector => {
            if (selector.includes(', ')) return controls.filter(c => c.type !== 'button');
            if (selector.startsWith('[data-smart-input=')) return controls.filter(c => c.dataset.smartInput);
            if (selector === '[data-smart-save]') return controls.filter(c => c.dataset.smartSave);
            if (selector === '[data-smart-form]') return p.forms;
            return [];
          };
          panel.shadowRoot.querySelector = () => null;
          p.field = (field, type, value, day, validity) => {
            const dataset = {smartInput: 'generic_ev', smartField: field};
            if (day != null) dataset.departureDay = day;
            const c = control(dataset, type, value, validity); controls.push(c); return c;
          };
          p.save = control({smartSave: 'generic_ev', vehicleName: 'Model Y'}, 'button');
          controls.push(p.save);
          p.bind = () => { panel._bindSettingDrafts(); panel._attachEvents(); };
          p.click = async () => { p.save.click(); await tick(); await tick(); };
          return p;
        }
        (async () => {
          const out = {};
          // Switching to Cheapest: the hidden floor edit is dropped; grid settings apply.
          const p = makePanel();
          const source = p.field('charge_from', 'select-one', 'solar_battery');
          const floor = p.field('home_battery_floor', 'number', '30');
          const target = p.field('target_soc', 'number', '80');
          const wed = p.field('departure_times', 'time', '', '2');
          const sat = p.field('departure_times', 'time', '09:00', '5');
          const price = p.field('max_grid_price_cents', 'number', '25');
          const reach = p.field('must_reach_by_departure', 'checkbox', false);
          const learn = p.field('auto_apply_suggestions', 'checkbox', true);
          p.bind();
          source.edit('cheapest'); floor.edit('40'); target.edit('90'); wed.edit('06:45'); sat.edit('');
          price.edit('12.25'); reach.edit(true); learn.edit(false);
          await p.click();
          out.cheapest = p.writes;
          out.cheapestNotice = p.panel._notice;
          out.cheapestDrafts = p.panel._settingDrafts.size;

          // Solar + home battery with grid after the floor sends the floor and the grid price.
          const grid = makePanel({...baseCar(), charge_from: 'cheapest'});
          const gSource = grid.field('charge_from', 'select-one', 'cheapest');
          const gFloor = grid.field('home_battery_floor', 'number', '30');
          const gAfter = grid.field('grid_after_floor', 'checkbox', false);
          const gPrice = grid.field('max_grid_price_cents', 'number', '25');
          grid.bind();
          gSource.edit('solar_battery'); gFloor.edit('0'); gAfter.edit(true); gPrice.edit('-1.5');
          await grid.click();
          out.gridAfter = grid.writes[0][1];

          // A hidden, invalid grid price does not block saving Solar only.
          const solar = makePanel({...baseCar(), charge_from: 'cheapest'});
          const sSource = solar.field('charge_from', 'select-one', 'cheapest');
          const sPrice = solar.field('max_grid_price_cents', 'number', '25');
          solar.bind(); sPrice.edit(''); sSource.edit('solar_only');
          await solar.click();
          out.solarOnly = {write: solar.writes[0][1], drafts: solar.panel._settingDrafts.size};

          // Local validation rejects before any request and keeps the edit.
          out.invalid = [];
          for (const [field, raw, day, validity] of [
              ['target_soc', '0'], ['target_soc', '44.5'], ['target_soc', '101'],
              ['home_battery_floor', '101'], ['home_battery_floor', '-1'],
              ['max_grid_price_cents', ''], ['max_grid_price_cents', 'abc'],
              ['departure_times', '25:00', '0'], ['departure_times', '', '3', {badInput: true}]]) {
            const v = makePanel({...baseCar(), charge_from: field === 'max_grid_price_cents' ? 'cheapest' : 'solar_battery'});
            const c = v.field(field, field === 'departure_times' ? 'time' : 'number', '7', day, validity);
            v.bind(); c.edit(raw);
            if (validity) c.listeners.input({target: c});
            await v.click();
            out.invalid.push({field, raw, writes: v.writes.length, type: v.panel._notice.type,
              message: v.panel._notice.message, vehicle: v.panel._notice.smartVehicle, drafts: v.panel._settingDrafts.size});
          }

          // The Tesla 50-100% range is HA's: its error is shown and the edit kept.
          const tesla = makePanel();
          tesla.reject = 'Tesla charge limits must be between 50% and 100%.';
          const tTarget = tesla.field('target_soc', 'number', '80');
          tesla.bind(); tTarget.edit('45');
          await tesla.click();
          out.tesla = {writes: tesla.writes.map(w => w[1]), notice: tesla.panel._notice, drafts: tesla.panel._settingDrafts.size};

          const none = makePanel();
          none.bind(); await none.click();
          out.none = {writes: none.writes.length, notice: none.panel._notice};

          // A poll shows another car selected on the shared charger mid-edit.
          const poll = makePanel();
          const pollPrice = poll.field('target_soc', 'number', '80');
          poll.bind(); pollPrice.edit('85');
          poll.panel._data.autoSettings.generic_ev.shared_charger_profile_id = 'car-b';
          out.pruned = poll.panel._pruneStaleProfileDrafts();
          out.pollDrafts = poll.panel._settingDrafts.size;
          out.pollNotice = poll.panel._notice;

          // The car changes between the preflight read and the POST: HA returns 409.
          const server = makePanel();
          server.conflict = {code: 'shared_profile_changed', error: 'Shared charger selection is changing.'};
          const serverTarget = server.field('target_soc', 'number', '80');
          server.bind(); serverTarget.edit('75');
          await server.click();
          out.server = {writes: server.writes.map(w => w[1]), drafts: server.panel._settingDrafts.size,
            notice: server.panel._notice, loads: server.loads};

          // Unsaved choices update the help text and which parts show.
          const formPanel = makePanel();
          const el = {charge_from: {value: 'solar_battery', addEventListener(name, fn) { this[name] = fn; }},
            grid_after_floor: {checked: false, addEventListener(name, fn) { this[name] = fn; }},
            help: {textContent: ''}, battery: {hidden: false}, grid: {hidden: false}};
          formPanel.forms.push({
            querySelectorAll: () => [el.charge_from, el.grid_after_floor],
            querySelector: selector => ({
              '[data-smart-field="charge_from"]': el.charge_from, '[data-smart-field="grid_after_floor"]': el.grid_after_floor,
              '[data-charge-from-help]': el.help, '[data-smart-part="battery"]': el.battery, '[data-smart-part="grid"]': el.grid,
            })[selector] || null,
          });
          formPanel.bind();
          const shown = () => ({battery: !el.battery.hidden, grid: !el.grid.hidden, help: el.help.textContent});
          out.sync = [shown()];
          el.grid_after_floor.checked = true; el.grid_after_floor.change(); out.sync.push(shown());
          el.charge_from.value = 'cheapest'; el.charge_from.change(); out.sync.push(shown());
          el.charge_from.value = 'solar_only'; el.charge_from.change(); out.sync.push(shown());

          const view = makePanel().panel;
          out.next = view._nextDeparture(baseCar());
          out.noDeparture = view._nextDeparture({...baseCar(), departure_times: {}});
          out.onlyPassedToday = view._nextDeparture({...baseCar(), departure_times: {'0': '07:00'}});
          out.laterToday = view._nextDeparture({...baseCar(), departure_times: {'0': '23:30', '1': '07:00'}});
          console.log(JSON.stringify(out));
        })().catch(err => { console.error(err); process.exit(1); });
        """
    )
    [(path, payload)] = result["cheapest"]
    assert path == "power_sync/ev/auto_schedule/settings"
    assert payload == {
        "vehicle_id": "generic_ev",
        "charge_from": "cheapest",
        "target_soc": 90,
        "departure_times": {"1": "07:00", "2": "06:45"},
        "max_grid_price_cents": 12.25,
        "must_reach_by_departure": True,
        "auto_apply_suggestions": False,
        "shared_charger_profile_id": "car-a",
        "expected_settings": {
            "charge_from": "solar_battery",
            "target_soc": 80,
            "departure_times": {"1": "07:00", "5": "09:00"},
            "max_grid_price_cents": 25,
            "must_reach_by_departure": False,
            "auto_apply_suggestions": True,
        },
    }
    assert result["cheapestNotice"]["message"] == (
        "Saved for Model Y and confirmed by Home Assistant: Charge from, Target, Departure times, "
        "Maximum grid price, Must reach target by departure, Learn from my trips. "
        "Applies from the next charging decision."
    )
    assert result["cheapestNotice"]["smartVehicle"] == "generic_ev"
    assert result["cheapestDrafts"] == 0

    grid = result["gridAfter"]
    assert {k: grid[k] for k in ("charge_from", "home_battery_floor", "grid_after_floor", "max_grid_price_cents")} == {
        "charge_from": "solar_battery", "home_battery_floor": 0, "grid_after_floor": True, "max_grid_price_cents": -1.5,
    }

    assert result["solarOnly"] == {
        "write": {
            "vehicle_id": "generic_ev", "charge_from": "solar_only", "shared_charger_profile_id": "car-a",
            "expected_settings": {"charge_from": "cheapest"},
        },
        "drafts": 0,
    }

    messages = {
        ("target_soc", "0"): "Target must be a whole percentage from 1 to 100.",
        ("target_soc", "44.5"): "Target must be a whole percentage from 1 to 100.",
        ("target_soc", "101"): "Target must be a whole percentage from 1 to 100.",
        ("home_battery_floor", "101"): "Keep home battery above must be a whole percentage from 0 to 100.",
        ("home_battery_floor", "-1"): "Keep home battery above must be a whole percentage from 0 to 100.",
        ("max_grid_price_cents", ""): "Enter a valid number for Maximum grid price.",
        ("max_grid_price_cents", "abc"): "Enter a valid number for Maximum grid price.",
        ("departure_times", "25:00"): "Enter a valid departure time for Monday.",
        ("departure_times", ""): "Enter a valid departure time for Thursday.",
    }
    for case in result["invalid"]:
        assert case["writes"] == 0 and case["type"] == "error" and case["drafts"] == 1, case
        assert case["vehicle"] == "generic_ev"
        assert case["message"] == messages[(case["field"], case["raw"])]

    tesla = result["tesla"]
    assert [w["target_soc"] for w in tesla["writes"]] == [45]
    assert tesla["notice"]["type"] == "error"
    assert tesla["notice"]["message"] == "Tesla charge limits must be between 50% and 100%."
    assert tesla["drafts"] == 1

    assert result["none"]["writes"] == 0
    assert result["none"]["notice"]["message"] == "No unsaved Smart Schedule changes for Model Y."

    assert result["pruned"] is True and result["pollDrafts"] == 0
    assert result["pollNotice"]["type"] == "warn"
    assert "different car was selected" in result["pollNotice"]["message"]

    server = result["server"]
    assert len(server["writes"]) == 1 and server["writes"][0]["shared_charger_profile_id"] == "car-a"
    assert server["drafts"] == 0
    assert server["notice"]["type"] == "warn" and "Not saved" in server["notice"]["message"]
    assert server["loads"] == 1

    battery_help = "Never uses the grid. Uses spare solar, then the home battery down to your floor."
    assert result["sync"] == [
        {"battery": True, "grid": False, "help": battery_help},
        {"battery": True, "grid": True, "help": battery_help},
        {"battery": False, "grid": True, "help": "Spare solar first, then grid at or below your price limit. Your home battery may also be used."},
        {"battery": False, "grid": False, "help": "Spare solar only. Never uses the grid or the home battery."},
    ]

    assert result["next"] == {"day": "1", "time": "07:00"}
    assert result["noDeparture"] is None
    assert result["onlyPassedToday"] == {"day": "0", "time": "07:00"}
    assert result["laterToday"] == {"day": "0", "time": "23:30"}


_OPT_CARD_SETUP = r"""
  const ent = {
    enabled: 'switch.power_sync_optimization_enabled', monitoring: 'switch.power_sync_monitoring_mode',
    profitMax: 'switch.power_sync_profit_max_mode', costNeutral: 'switch.power_sync_cost_neutral',
    chargeByTime: 'switch.power_sync_charge_by_time',
  };
  const rows = [
    { group: 'main', kind: 'switch', entity: ent.enabled, label: 'Smart Optimization', editor: 'optimizer' },
    { group: 'main', kind: 'switch', entity: ent.monitoring, label: 'Monitoring only' },
    { group: 'goal', kind: 'link', entity: ent.costNeutral, label: 'Daily supply charge', editor: 'cost_neutral' },
    { group: 'goal', kind: 'switch', entity: ent.chargeByTime, label: 'Charge by time', editor: 'charge_by_time' },
    { group: 'tuning', kind: 'switch', entity: 'switch.power_sync_away_mode', label: 'Away mode' },
  ];
  const st = v => ({ state: v, attributes: {}, last_updated: '2026-11-24T00:00:00Z' });
  const render = (states, data) => {
    if (data) T.psApiCache.set('power_sync/optimization', { at: Date.now(), data, promise: null });
    else T.psApiCache.delete('power_sync/optimization');
    const card = new T.PsOptimizerCard();
    card._config = { entities: ent, rows };
    card._hass = { states: Object.fromEntries(Object.entries(states).map(([k, v]) => [ent[k] || k, st(v)])) };
    card._render();
    return card;
  };
  const base = { enabled: 'on', monitoring: 'off', profitMax: 'off', costNeutral: 'off', chargeByTime: 'off', 'switch.power_sync_away_mode': 'off' };
  const ok = { access_state: 'support', can_optimize: true };
"""


def test_optimizer_card_states_what_it_is_doing_in_one_line():
    out = _run_board(_OPT_CARD_SETUP + r"""
  const status = html => (html.match(/<p class="opt-status" role="status">(.*?)<\/p>/) || [])[1];
  console.log(JSON.stringify({
    off: status(render({ ...base, enabled: 'off' }, { enabled: false, licensing: ok }).innerHTML),
    monitoring: status(render({ ...base, monitoring: 'on' }, { enabled: true, monitoring_mode: true, licensing: ok }).innerHTML),
    neutral: status(render({ ...base, costNeutral: 'on' }, { enabled: true, cost_neutral_enabled: true, licensing: ok }).innerHTML),
    stale: status(render(base, { enabled: true, is_stale: true, licensing: ok }).innerHTML),
    expired: status(render(base, { enabled: true, licensing: { access_state: 'expired', can_optimize: false } }).innerHTML),
    loading: T.psOptimizerStatus({ states: {} }, ent, null),
    // Switches were just changed; the cached payload still has the old values.
    monitoringJustOff: status(render(base, { enabled: true, monitoring_mode: true, licensing: ok }).innerHTML),
    optimiserJustOff: status(render({ ...base, enabled: 'off' }, { enabled: true, licensing: ok }).innerHTML),
    unavailableUsesCache: status(render({ ...base, monitoring: 'unavailable' }, { enabled: true, monitoring_mode: true, licensing: ok }).innerHTML),
    empty: render({}, null).innerHTML,
  }));
""")
    assert out["off"] == "Smart Optimization is off. The battery follows its own settings."
    assert out["monitoring"] == (
        "Smart Optimization is planning only. Monitoring mode is on, so no battery commands are sent."
    )
    assert out["neutral"] == "Smart Optimization is controlling the battery, aiming for Cost Neutral."
    assert out["stale"].endswith("aiming for Standard. The plan is out of date.")
    assert out["expired"] == "Smart Optimization is paused, waiting for HA optimiser access."
    assert out["loading"] == "Checking optimiser status…"
    assert out["monitoringJustOff"] == "Smart Optimization is controlling the battery, aiming for Standard."
    assert out["optimiserJustOff"] == "Smart Optimization is off. The battery follows its own settings."
    assert out["unavailableUsesCache"].startswith("Smart Optimization is planning only.")
    assert out["empty"] == '<p class="empty">None of these settings are available right now.</p>'


def test_optimizer_card_offers_one_goal_with_its_description_and_requirement():
    out = _run_board(_OPT_CARD_SETUP + r"""
  const profit = render({ ...base, profitMax: 'on' }, {
    enabled: true, profit_max_mode: true, licensing: ok,
    profit_max_solar_export: { capability: { supported: false, reason: 'export_limit_not_configured' } },
  }).innerHTML;
  const neutral = render({ ...base, costNeutral: 'on' }, {
    enabled: true, cost_neutral_enabled: true, cost_neutral: { reason: 'covered' }, licensing: ok,
  }).innerHTML;
  const offline = render({ ...base, profitMax: 'unavailable', costNeutral: 'unavailable', enabled: 'off' }, { enabled: false, licensing: ok }).innerHTML;
  const noGoals = render({ enabled: 'on', monitoring: 'off', chargeByTime: 'on' }, {
    enabled: true, licensing: ok, config: { charge_by_time_target_soc: 90, charge_by_time_target_time: '17:15' },
  }).innerHTML;
  const pressed = html => [...html.matchAll(/data-goal="(\w+)"/g)].map(m => m[1])
    .filter(id => new RegExp(`aria-pressed="true" data-goal="${id}"`).test(html));
  console.log(JSON.stringify({ profit, neutral, offline, noGoals, pressedProfit: pressed(profit), pressedNeutral: pressed(neutral) }));
""")
    profit = out["profit"]
    for title in ("Standard", "Profit Max", "Cost Neutral"):
        assert f"{title}</span>" in profit or f"{title}<span" in profit
    assert out["pressedProfit"] == ["profit"]
    assert out["pressedNeutral"] == ["neutral"]
    assert "Exports whenever it earns more than it costs." in profit
    assert "Exports only until today’s costs are covered" in profit
    # The backend's own capability refusal, shown on the goal that is on.
    assert "Solar export stays off until you set a maximum grid export" in profit
    # "covered" means planned exports cover the target, not that exports stopped.
    assert "Planned battery exports cover the rest of today’s costs." in out["neutral"]
    assert "kept for the home" not in out["neutral"]
    assert "Solar export stays off" not in out["neutral"]
    # Unavailable switches are visibly disabled; a saved goal still explains
    # that it only applies once Smart Optimization is on.
    assert out["offline"].count("disabled>") >= 3
    assert "Unavailable right now." in out["offline"]
    assert "Saved now, used when Smart Optimization is on." in out["offline"]
    # No goal entities, no goal choice; Charge by time shows its target.
    assert "data-goal" not in out["noGoals"]
    assert "Target: 90% by 17:15." in out["noGoals"]
    assert "Mode:" not in profit


def test_optimizer_switch_is_disabled_only_when_the_backend_would_refuse_it():
    out = _run_board(_OPT_CARD_SETUP + r"""
  const enabledSwitch = html => (html.match(/<button type="button" class="switch"[^>]*data-i="0"[^>]*>/) || [''])[0];
  const cases = {
    expired: { access_state: 'expired', can_optimize: false, requires_resume: true },
    revoked: { access_state: 'installation_revoked', can_optimize: false },
    recovery: { access_state: 'support', can_optimize: false, recovery_pending: true, requires_resume: true },
    resumable: { access_state: 'support', can_optimize: false, would_allow: true, requires_resume: true },
    checking: { access_state: 'checking', can_optimize: false },
    ok,
  };
  const result = {};
  for (const [name, licensing] of Object.entries(cases)) {
    const html = render({ ...base, enabled: 'off' }, { enabled: false, licensing }).innerHTML;
    result[name] = { html, sw: enabledSwitch(html) };
  }
  // Turning it off is never refused.
  result.onExpired = enabledSwitch(render(base, { enabled: true, licensing: cases.expired }).innerHTML);
  console.log(JSON.stringify(result));
""")
    for name in ("expired", "revoked", "recovery"):
        assert " disabled" in out[name]["sw"], name
        assert "HA optimiser access" in out[name]["html"], name
    assert "HA optimiser access has expired." in out["expired"]["html"]
    assert "restoring its battery controls" in out["recovery"]["html"]
    for name in ("resumable", "checking", "ok"):
        assert "disabled" not in out[name]["sw"], name
    assert "resumes optimisation after an interruption" in out["resumable"]["html"]
    assert "Open PowerSync integration options" not in out["ok"]["html"]
    assert "disabled" not in out["onExpired"]


def test_optimizer_goal_choice_uses_the_existing_switch_services():
    out = _run_board(_OPT_CARD_SETUP + r"""
  const click = (states, goal, data) => {
    const card = render(states, data);
    const calls = [];
    card._call = (...args) => calls.push(args);
    const btn = { dataset: { goal }, disabled: false, getAttribute: () => 'false' };
    card._onClick({ target: { closest: sel => (sel === 'button[data-goal]' ? btn : null) } });
    return calls;
  };
  const d = { enabled: true, licensing: ok };
  console.log(JSON.stringify({
    standardFromProfit: click({ ...base, profitMax: 'on' }, 'standard', d),
    standardFromNeutral: click({ ...base, costNeutral: 'on' }, 'standard', d),
    profit: click(base, 'profit', d),
    neutral: click({ ...base, profitMax: 'on' }, 'neutral', d),
    // Profit Max was just chosen but HA has not reported it on yet.
    standardWhilePending: click(base, 'standard', d),
    standardSkipsUnavailable: click({ ...base, costNeutral: 'unavailable' }, 'standard', d),
  }));
""")
    both_off = [
        ["homeassistant", "turn_off", {"entity_id": "switch.power_sync_profit_max_mode"}],
        ["homeassistant", "turn_off", {"entity_id": "switch.power_sync_cost_neutral"}],
    ]
    # Standard never trusts possibly stale switch states.
    assert out["standardFromProfit"] == both_off
    assert out["standardFromNeutral"] == both_off
    assert out["standardWhilePending"] == both_off
    assert out["standardSkipsUnavailable"] == both_off[:1]
    assert out["profit"] == [["homeassistant", "turn_on", {"entity_id": "switch.power_sync_profit_max_mode"}]]
    # The backend turns Profit Max off itself when Cost Neutral starts.
    assert out["neutral"] == [["homeassistant", "turn_on", {"entity_id": "switch.power_sync_cost_neutral"}]]


def test_optimizer_settings_hide_car_inputs_until_a_vehicle_or_charger_exists():
    out = _run_board(r"""
  (async () => {
    const fields = T.PS_SETTING_EDITORS.optimizer.fields;
    const seed = (path, data) => {
      if (data === undefined) T.psApiCache.delete(path);
      else T.psApiCache.set(path, { at: Date.now(), data, promise: null });
    };
    const noLoadpoints = { success: true, loadpoints: [] };
    const gate = async (vehicles, values = {}, loadpoints = noLoadpoints) => {
      seed('power_sync/ev/vehicles', vehicles);
      seed('power_sync/ev/loadpoints/status', loadpoints);
      const dialog = new T.PsSettingsDialog();
      dialog._hass = {};
      dialog._values = values;
      return dialog._gateFields(fields);
    };
    console.log(JSON.stringify({
      none: await gate({ success: true, vehicles: [] }),
      charger: await gate({ success: true, vehicles: [{ vehicle_id: 'ocpp_1', brand: 'generic' }] }),
      savedOn: await gate({ success: true, vehicles: [] }, { ev_integration: true }),
      unknown: await gate(undefined),
      failed: await gate({ success: false, error: 'boom' }),
      // A standalone OCPP or Zaptec charger appears only in loadpoint status.
      standaloneCharger: await gate({ success: true, vehicles: [] }, {}, { success: true, loadpoints: [{ id: 'zaptec_1' }] }),
      loadpointsFailed: await gate({ success: true, vehicles: [] }, {}, { success: false, error: 'boom' }),
    }));
  })().catch(err => { console.error(err); process.exit(1); });
""")
    car = {"ev_integration", "use_historical_ev_data"}
    assert out["none"]["hidden"] is True
    assert not car & set(out["none"]["fields"])
    assert "backup_reserve" in out["none"]["fields"]
    assert car <= set(out["charger"]["fields"])
    assert "ev_integration" in out["savedOn"]["fields"]
    assert "use_historical_ev_data" not in out["savedOn"]["fields"]
    for case in ("unknown", "failed", "standaloneCharger", "loadpointsFailed"):
        assert car <= set(out[case]["fields"]), case
        assert out[case]["hidden"] is False


def test_optimizer_settings_use_the_shared_schema_groups():
    out = _run_board(r"""
  const schema = {
    groups: [
      { key: 'grid_charging', title: 'Grid charging' },
      { key: 'battery_export', title: 'Battery export' },
      { key: 'site_dispatch', title: 'Site limits & dispatch' },
    ],
    fields: {
      allow_grid_charge: { group: 'grid_charging' },
      min_export_price: { group: 'battery_export' },
      max_grid_export_w: { group: 'site_dispatch' },
    },
  };
  const fields = ['max_grid_export_w', 'min_export_price', 'allow_grid_charge', 'ungrouped'];
  console.log(JSON.stringify({
    grouped: T.psGroupedFieldsHtml(fields, schema, key => `[${key}]`),
    legacy: T.psGroupedFieldsHtml(fields, { fields: {} }, key => `[${key}]`),
    editor: T.PS_SETTING_EDITORS.optimizer.fields,
  }));
""")
    grouped = out["grouped"]
    # Groups follow the schema order, not the editor's field order.
    assert grouped.index("Grid charging") < grouped.index("Battery export") < grouped.index("Site limits &amp; dispatch")
    assert grouped.index("[allow_grid_charge]") < grouped.index("[min_export_price]") < grouped.index("[max_grid_export_w]")
    assert grouped.endswith("[ungrouped]")
    # An older backend without groups keeps the flat editor order.
    assert out["legacy"] == "[max_grid_export_w][min_export_price][allow_grid_charge][ungrouped]"
    for key in ("allow_grid_charge", "max_grid_charge_price", "min_export_price", "block_battery_export"):
        assert key in out["editor"]


def test_monitoring_row_is_disabled_when_the_connection_is_read_only():
    out = _run_board(_OPT_CARD_SETUP + r"""
  const monitoringSwitch = html => (html.match(/<button type="button" class="switch"[^>]*data-i="1"[^>]*>/) || [''])[0];
  const locked = render({ ...base, monitoring: 'on' }, { enabled: true, monitoring_mode: true, licensing: ok });
  locked._hass.states[ent.monitoring].attributes = { locked_on: true, locked_reason: 'telemetry_only_connection' };
  locked._render();
  const free = render({ ...base, monitoring: 'on' }, { enabled: true, monitoring_mode: true, licensing: ok });
  console.log(JSON.stringify({ locked: locked.innerHTML, lockedSwitch: monitoringSwitch(locked.innerHTML), freeSwitch: monitoringSwitch(free.innerHTML) }));
""")
    assert " disabled" in out["lockedSwitch"]
    assert "Always on: this battery connection is read-only." in out["locked"]
    assert "disabled" not in out["freeSwitch"]


def test_classic_optimiser_status_says_when_it_only_plans():
    script = (
        "const fs = require('fs'); const vm = require('vm');"
        + BROWSER_STUBS
        + r"""
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
  const make = vm.runInContext('_optimizerStatus', context);
  const card = make(n => `sensor.power_sync_${n}`, false, false, 'switch.power_sync_monitoring_mode');
  const first = (card.cards || [card])[0];
  const body = first.label.replace(/^\[\[\[|\]\]\]$/g, '');
  const label = new Function('states', body);
  const states = mon => ({
    'sensor.power_sync_optimization_status': { state: 'self_consumption', attributes: { power_w: 0 } },
    'switch.power_sync_monitoring_mode': { state: mon },
  });
  const legacy = make(n => `sensor.power_sync_${n}`);
  console.log(JSON.stringify({
    name: first.name,
    monitoring: label(states('on')),
    controlling: label(states('off')),
    legacy: new Function('states', (legacy.cards || [legacy])[0].label.replace(/^\[\[\[|\]\]\]$/g, ''))(states('on')),
  }));
"""
    )
    result = subprocess.run(["node", "-e", script, str(STRATEGY_PATH)], check=True, capture_output=True, text=True, timeout=20)
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["name"] == "Optimiser"
    assert out["monitoring"] == "Monitoring only, no commands sent. Plan: Self consumption"
    assert out["controlling"] == "Self consumption"
    assert out["legacy"] == "Self consumption"



def test_optimizer_card_refetches_access_without_other_cards():
    out = _run_board(_OPT_CARD_SETUP + r"""
  const card = render(base, { enabled: true, licensing: ok });
  const realNow = Date.now, start = Math.floor(realNow() / 60_000) * 60_000 + 1_000;
  Date.now = () => start;
  const first = card._signature();
  Date.now = () => start + 30_000;
  const same = card._signature();
  Date.now = () => start + 61_000;
  const later = card._signature();
  Date.now = realNow;
  console.log(JSON.stringify({ stable: first === same, refreshes: first !== later }));
""")
    assert out == {"stable": True, "refreshes": True}


def test_plan_chip_explains_blocked_optimizer_command():
    out = _run_board(r"""
  console.log(JSON.stringify({
    gateway: T.psCommandFailureChip({ command: 'force_charge', reason: 'gateway_unreachable', message: 'Timed out <gw>' }),
    ev: T.psCommandFailureChip({ command: 'force_charge', reason: 'ev_headroom_reserved' }),
    export: T.psCommandFailureChip({ command: 'force_discharge', reason: 'something_new' }),
    none: T.psCommandFailureChip(null),
  }));
""")
    assert "Charge blocked" in out["gateway"] and "Gateway unreachable" in out["gateway"]
    assert 'title="Timed out &lt;gw&gt;"' in out["gateway"]
    assert "EV reservation held" in out["ev"]
    assert "Export blocked" in out["export"] and "Command refused" in out["export"]
    assert out["none"] == ""


def test_smart_schedule_card_is_one_section_and_shows_learning_once():
    result = _run(
        "const fs = require('node:fs'); const vm = require('node:vm');"
        + BROWSER_STUBS
        + f"const strategy = {json.dumps(str(STRATEGY_PATH))};"
        + _SMART_EDITOR_SETUP
        + r"""
        const panel = new Panel();
        panel._hass = {config: hassConfig};
        // Legacy keys (departure_time, priority, ...) are what older apps read; the card ignores them.
        const car = {vehicle_id:'VIN8420', enabled:true, charge_from:'solar_battery', target_soc:70,
          departure_times:{'1':'07:00','5':'09:00'}, max_grid_price_cents:25, home_battery_floor:0,
          grid_after_floor:false, must_reach_by_departure:false, auto_apply_suggestions:true,
          departure_time:'06:00', priority:'time_critical', charge_source:'solar_battery', limit_grid_import:true,
          stop_at_battery_floor:true, consume_battery_level:0, preserve_home_battery:false, min_battery_to_start:0,
          departure_priorities:{}, departure_max_grid_price_cents:{}};
        const cheap = {...car, vehicle_id:'VIN9000', charge_from:'cheapest', home_battery_floor:30,
          departure_times:{}, auto_apply_suggestions:false, must_reach_by_departure:true};
        const advice = {status:'ready', history_days:20, typical_plug_in_soc:33.2, auto_apply:true,
          suggestions:[{kind:'target_soc', suggested:55, current:70, typical_daily_use_soc:35}],
          conflicts:[{kind:'target_unreachable_without_grid', message:'70% is not reachable without grid',
            options:[{action:'set_target_soc', target_soc:65},{action:'allow_grid_after_floor', stop_at_battery_floor:false}]}]};
        panel._data = {autoSettings:{VIN8420:car, VIN9000:cheap}, autoStatus:{settings:{VIN8420:car, VIN9000:cheap},
          states:{VIN8420:{vehicle_id:'VIN8420', setting_suggestions:advice}}}, vehicleConfigs:[]};
        panel._loadpoints = () => [];
        console.log(JSON.stringify({
          card: panel._smartScheduleCard(),
          suggestions: panel._smartScheduleSuggestionsHtml({loadpoint_id:'VIN8420'}),
        }));
        """
    )
    card = result["card"]
    battery_row, cheap_row = card.split('<div class="smart-row">')[1:]

    for removed in (
        "Advanced", "smart-advanced", "Strategy", "Solar Only", "Prefer Solar", "Meet Deadline",
        "Start only above", "Keep home battery for the house", "Stop the car at that level",
        "Limit grid import", "Weekday overrides", "Departure 06:00", "06:00", "Save times", "Save target",
        "data-departure-clear", "departure_priorities",
    ):
        assert removed not in card, removed

    ordered = [
        "data-smart-toggle=",
        ">Charge from</label>",
        ">Keep home battery above (%)</label>",
        ">Use grid after the floor to be ready by departure</label>",
        ">Target (%)</label>",
        "Departure times (HA local time)",
        ">Maximum grid price (c/kWh)</label>",
        ">Must reach target by departure (may buy grid above the limit)</label>",
        ">Learn departure times and target from my trips</label>",
        "Updates the target and departure times daily.",
        "data-smart-save=",
        "Capacity override (kWh)",
    ]
    positions = [battery_row.index(text) for text in ordered]
    assert positions == sorted(positions)

    assert "Target 70% | Next departure Tue 07:00 | Solar + home battery (above its backup reserve)" in battery_row
    assert "Target 70% | No departure set | Any source | Grid up to 25 c/kWh" in cheap_row
    for label in ("Any source", "Solar + home battery", "Solar only"):
        assert f">{label}</option>" in battery_row
    assert '<option value="solar_battery" selected>Solar + home battery</option>' in battery_row
    assert "Never uses the grid. Uses spare solar, then the home battery down to your floor." in battery_row
    assert "0% keeps it above its backup reserve." in battery_row
    assert "Spare solar first, then grid at or below your price limit. Your home battery may also be used." in cheap_row

    # Solar + home battery without grid after the floor never uses the grid.
    assert 'data-smart-part="battery" >' in battery_row
    assert 'data-smart-part="grid" hidden>' in battery_row
    assert 'data-smart-part="battery" hidden>' in cheap_row
    assert 'data-smart-part="grid" >' in cheap_row
    assert 'data-smart-field="must_reach_by_departure" checked>' in cheap_row

    days = re.findall(r'data-smart-field="departure_times" data-departure-day="(\d)" aria-label="(\w+) departure" value="([0-9:]*)"', battery_row)
    assert days == [("0", "Monday", ""), ("1", "Tuesday", "07:00"), ("2", "Wednesday", ""), ("3", "Thursday", ""),
                    ("4", "Friday", ""), ("5", "Saturday", "09:00"), ("6", "Sunday", "")]

    # Learning from trips is one toggle, in the editor only.
    learn = "Learn departure times and target from my trips"
    assert battery_row.count(learn) == 1 and cheap_row.count(learn) == 1
    assert learn not in result["suggestions"] and "checkbox" not in result["suggestions"]
    assert 'data-smart-field="auto_apply_suggestions" checked>' in battery_row
    assert 'data-smart-field="auto_apply_suggestions" >' in cheap_row
    assert "Learning departure times and target from 20 days of trips; usually plugs in around 33%." in battery_row
    assert 'data-suggestion-accept="VIN8420"' in result["suggestions"]
    assert result["suggestions"].count('data-suggestion-option="VIN8420"') == 2


def test_plan_history_battery_cells_stay_fixed_as_now_advances():
    """Ticket 439: past Battery cells repainted on every live update.

    Cells were anchored to now - 12 h, so each render sampled measured battery
    power at different instants and noise around the 300 W deadband flipped
    Hold / Power the home. Cells now sit on clock quarter-hours.
    """
    out = _run_board(r"""
  class El {
    constructor(tag = '') { this.tag = tag; this.children = []; this.attrs = {}; this.style = {}; }
    appendChild(el) { this.children.push(el); }
    setAttribute(k, v) { this.attrs[k] = v; }
    set textContent(v) { this.text = v; this.children = []; }
    get textContent() { return this.text || ''; }
  }
  context.document.createElementNS = (_, tag) => new El(tag);
  const RealDate = Date;
  let fake = new RealDate(2026, 10, 30, 8, 24, 0).getTime();
  class FakeDate extends RealDate {
    constructor(...a) { if (a.length) super(...a); else super(fake); }
    static now() { return fake; }
  }
  context.Date = FakeDate;
  // Measured battery power hovers around the 300 W deadband: a deterministic
  // pseudo-random 0.2 / 0.45 kW reading every 10 s.
  const base = fake - 13 * 3600000, bat = [];
  let seed = 439;
  for (let t = base; t <= fake + 600000; t += 10000) {
    seed = (seed * 1103515245 + 12345) % 2147483648;
    bat.push([t, seed % 7 < 3 ? 0.45 : 0.2]);
  }
  const start = fake;
  const ts = Array.from({length: 8}, (_, i) => new FakeDate(start + i * 1800000).toISOString());
  const data = {schedule: {timestamps: ts, action: ts.map(() => 'self_consumption')}};
  const card = new T.PsPlanCard(); card._hass = {config: {currency: 'AUD'}, states: {}};
  card._config = {entities: {battery: 'sensor.ps_battery_power', grid: 'sensor.ps_grid_power'}};
  context.getComputedStyle = () => ({getPropertyValue: name => name});
  card._api = () => data;
  card._loadHistory = () => {};
  const en = card.ents;
  card._hist = {[en.battery]: bat};
  const svg = new El('svg'); svg.clientWidth = 1200; svg.clientHeight = 320;
  card.querySelector = s => s === 'svg.dayline' ? svg : null;
  const pastCells = () => {
    svg.children = [];
    card._model = card._buildModel(data);
    card._draw();
    const nowX = card._geo.x(card._model.nowH);
    const cutoff = card._geo.x(card._model.nowH - 0.5);
    const map = {};
    for (const e of svg.children) {
      if (e.tag !== 'rect' || e.attrs.opacity !== 0.45) continue;
      const cx = Number(e.attrs.x) + Number(e.attrs.width) / 2;
      if (cx > cutoff || cx >= nowX) continue;
      // Key by the clock time of the cell's centre.
      const h = card._model.start + (cx - card._geo.x(card._model.start)) / (card._geo.x(1) - card._geo.x(0));
      map[Math.floor(h * 4) / 4] = e.attrs.fill;
    }
    return map;
  };
  const first = pastCells();
  fake += 37000;
  const second = pastCells();
  fake += 83000;
  const third = pastCells();
  const keys = Object.keys(first).filter(k => k in second && k in third && Number(k) > card._model.start + 0.25);
  const changed = keys.filter(k => first[k] !== second[k] || first[k] !== third[k]);
  console.log(JSON.stringify({n: keys.length, changed: changed.length,
    fills: [...new Set(Object.values(first))].sort()}));
""")
    assert out["n"] >= 40
    assert out["fills"] == ["--hold", "--purple"]
    assert out["changed"] == 0


def test_solar_forecast_adds_planned_curtailment_back():
    """Owner report 2026-11-30: the Solar and load forecast dipped to the
    home load in a 0c import window because the plan's zero-value export ties
    with curtailment. The chart must show what the panels can produce."""
    out = _run_board(r"""
  const ts = ['2026-12-01T00:00:00Z', '2026-12-01T00:05:00Z', '2026-12-01T00:10:00Z'];
  const curtailed = T.psForecastSeries({ forecast_series: { timestamps: ts, interval_minutes: 5,
    raw_forecast_values_kw: [11.67, 12.07, 12.43], planned_forecast_values_kw: [11.67, 4.35, 4.03],
    curtailment_values_kw: [0, 7.72, 8.4], load_forecast_values_kw: [4, 4, 4] } });
  const plannedOnly = T.psForecastSeries({ forecast_series: { timestamps: ts,
    planned_forecast_values_kw: [1, 2, 3], load_forecast_values_kw: [1, 1, 1] } });
  const greedy = T.psForecastSeries({ forecast_series: { timestamps: ts,
    solar_forecast_values_kw: [5, 6, 7], load_forecast_values_kw: [1, 1, 1] } });
  console.log(JSON.stringify({ curtailed: curtailed.solar.map(v => Math.round(v * 100) / 100),
    plannedOnly: plannedOnly.solar, greedy: greedy.solar }));
""")
    assert out["curtailed"] == [11.67, 12.07, 12.43]
    assert out["plannedOnly"] == [1, 2, 3]
    assert out["greedy"] == [5, 6, 7]


def test_right_now_tiles_open_details_and_cars_link_to_car_charging():
    out = _run_board(r"""
  const s = (state, unit) => ({ state: String(state), attributes: unit ? { unit_of_measurement: unit } : {} });
  const card = new T.PsNowCard();
  card._hass = { states: { solar: s(0, 'kW'), home: s(1.4, 'kW'), battery: s(1.4, 'kW'), grid: s(0, 'kW') }, config: {} };
  card._config = { entities: { solar: 'solar', home: 'home', battery: 'battery', grid: 'grid' }, weather: false };
  const lp = { loadpoints: [
    { vin: 'a', vehicle_name: 'W3RT1E', connected: true, site_presence: 'home', current_power_kw: 0, soc: 45, confidence: 'measured' },
    { vin: 'b', vehicle_name: 'TESSY', connected: true, site_presence: 'home', current_power_kw: 7.2, soc: 60, confidence: 'measured' },
    { vin: 'b', loadpoint_id: 'z', vehicle_name: 'TESSY', connected: true, current_power_kw: 7.2, soc: 60 },
    { vin: 'c', vehicle_name: 'Away', connected: false, site_presence: 'away', current_power_kw: 0, soc: 70 },
    { vin: 'd', vehicle_name: 'Unknown power', connected: true, current_power_kw: 3, confidence: 'commanded' } ] };
  card._api = path => (path === 'power_sync/ev/loadpoints/status' ? lp : null);
  card._render();
  const html = card.innerHTML;
  const signals = [];
  card._signal = (name, detail) => signals.push([name, detail.metric || detail.key]);
  const click = attrs => card._onTileClick({ target: { closest: () => ({ dataset: attrs }) } });
  click({ detail: 'battery' }); click({ goto: 'ev' });
  console.log(JSON.stringify({ html, signals, cars: T.psShownCars(lp).map(c => [c.name, c.sub]) }));
""")
    html = out["html"]
    for metric in ("solar", "home", "battery", "grid"):
        assert f'<button type="button" class="read' in html and f'data-detail="{metric}"' in html
    assert html.count('data-goto="ev"') == 2
    assert "Show battery history" in html and "Show car charging" in html
    assert out["cars"] == [["W3RT1E", "Plugged in · 45%"], ["TESSY", "Charging · 60%"]]
    assert "Away" not in html
    # The To bar includes car charging.
    assert "--blue);flex:7.20" in html
    assert out["signals"] == [["ps-detail-open", "battery"], ["ps-goto", "ev"]]


def test_today_and_energy_cards_open_the_right_now_details():
    """Ticket #191: totals outside Right now open the same history detail."""
    out = _run_board(r"""
  const kwh = v => ({ state: String(v), attributes: { unit_of_measurement: 'kWh' } });
  const states = { load: kwh(10), ev: kwh(2), charge: kwh(3), solarDay: kwh(12), home: kwh(1) };
  const make = (cls, entities, detail) => {
    const card = new cls();
    card._config = { entities, detail };
    card._hass = { states, config: { currency: 'AUD' }, locale: {}, callApi: async () => null };
    card._histAt = Date.now();
    card._api = () => null;
    card._render();
    return card;
  };
  const today = { load: 'load', evCharge: 'ev', batteryCharge: 'charge', solar: 'solarDay' };
  const power = { home: 'home', battery: 'battery', solar: 'solar' };
  const card = make(T.PsTodayCard, today, power);
  const signals = [];
  card._signal = (name, d) => signals.push([name, d.metric, d.entities.solar, d.opener.id]);
  const button = { id: 'button', dataset: { detail: 'solar' } };
  const value = { id: 'value', dataset: { detail: 'solar' }, previousElementSibling: { querySelector: () => button } };
  card._onDetailClick({ target: { closest: () => button } });
  card._onDetailClick({ target: { closest: () => value } });
  card._onDetailClick({ target: { closest: () => null } });
  console.log(JSON.stringify({
    today: card.innerHTML, signals, plain: make(T.PsTodayCard, today).innerHTML,
    energy: make(T.PsEnergyCard, { home: 'home', grid: 'grid' }, power).innerHTML,
  }));
""")
    for metric in ("home", "battery", "solar"):
        assert f'<button type="button" class="more" data-detail="{metric}"' in out["today"]
    assert "<dt>EV charged</dt><dd>2.0 kWh</dd>" in out["today"]
    # The detail reads power sensors, not the card's daily energy sensors.
    assert out["signals"] == [["ps-detail-open", "solar", "solar", "button"]] * 2
    assert "data-detail" not in out["plain"]
    assert 'data-detail="home"' in out["energy"]
    # No button without a power sensor to show.
    assert 'data-detail="grid"' not in out["energy"] and "Grid</span>" in out["energy"]

    now, *others = _run_strategy(False)["detailEntities"]
    assert now and now["battery"] and others == [now, now]


def test_shown_cars_reports_unknown_power_without_inventing_a_reading():
    out = _run_board(r"""
  const cars = T.psShownCars({ loadpoints: [
    { vin: 'd', vehicle_name: 'Car', connected: true, current_power_kw: 3, confidence: 'commanded', soc: 50 },
    { vin: 'e', vehicle_name: 'Parked', connected: false, current_power_kw: 0 } ] });
  console.log(JSON.stringify(cars.map(c => [c.name, Number.isFinite(c.kw), c.sub])));
""")
    assert out == [["Car", False, "Plugged in · power not reported · 50%"]]


def test_detail_rolling_ranges_match_the_mobile_history_screen():
    out = _run_board(r"""
  console.log(JSON.stringify({
    monday: T.psRollingRange('2026-11-30', 'week'),
    sunday: T.psRollingRange('2026-11-29', 'week'),
    month: T.psRollingRange('2026-11-30', 'month'),
    monthStart: T.psRollingRange('2026-12-02', 'month'),
    year: T.psRollingRange('2026-11-30', 'year'),
    clamp: T.psShiftDate('2026-03-31', 'month', -1),
  }));
""")
    assert out["monday"] == {"ends": ["2026-11-29", "2026-11-30"], "from": "2026-11-24"}
    assert out["sunday"] == {"ends": ["2026-11-29"], "from": "2026-11-23"}
    assert out["month"] == {"ends": ["2026-10-31", "2026-11-30"], "from": "2026-10-31"}
    assert out["monthStart"] == {"ends": ["2026-11-30", "2026-12-02"], "from": "2026-11-03"}
    assert out["year"] == {"ends": ["2026-11-30"], "from": "2026-01-01"}
    assert out["clamp"] == "2026-02-28"


def test_detail_loads_day_power_and_rolling_week_energy():
    """Codex review on #245: recorder rows are state changes, so a constant
    load reported once must count for its whole duration, and HA's time zone
    (not the browser's) sets the day and the rolling-week buckets."""
    out = _run_board(r"""
  process.env.TZ = 'UTC';
  vm.runInContext(`Date.now = () => ${Date.parse('2026-12-02T00:00:00Z')}`, context);
  const calls = [];
  const d = new T.PsDetailDialog();
  d._metric = 'grid';
  d._config = { entities: { grid: 'sensor.grid' } };
  // Sydney (UTC+11 in summer): 30 Nov starts at 29 Nov 13:00 UTC.
  const day0 = Date.parse('2026-11-29T13:00:00Z');
  const rows = [
    { entity_id: 'sensor.grid', state: '2000', last_changed: new Date(day0).toISOString() },
    { state: '-3000', last_changed: new Date(day0 + 3600000).toISOString() },
    { state: 'unavailable', last_changed: new Date(day0 + 2 * 3600000).toISOString() },
    { state: '0', last_changed: new Date(day0 + 2.5 * 3600000).toISOString() },
  ];
  // Calendar buckets at Sydney midnights, as the integration returns them.
  const cal = (end, n) => Array.from({ length: n }, (_, i) => ({ timestamp: new Date(Date.parse(end + 'T13:00:00Z') - 86400000 - i * 86400000).toISOString(),
    grid_import: 2000, grid_export: 5000, solar_generation: 0, home_consumption: 0, battery_charge: 0, battery_discharge: 0 }));
  let failWeekBefore = false;
  d._hass = { config: { time_zone: 'Australia/Sydney' }, states: { 'sensor.grid': { state: '0', attributes: { unit_of_measurement: 'W' } } }, callApi: async (method, path) => {
    calls.push(path);
    if (path.startsWith('history/period/')) return [rows];
    if (path.includes('period=day')) return { success: true, time_series: [] };
    if (path.includes('end_date=2026-11-29')) return failWeekBefore ? { success: false, error: 'boom' } : { success: true, time_series: cal('2026-11-29', 7) };
    if (path.includes('end_date=2026-11-30')) return { success: true, time_series: cal('2026-11-30', 1) };
    return null;
  } };
  (async () => {
    const day = await d._fetch('day', '2026-11-30');
    const week = await d._fetch('week', '2026-11-30');
    T.psApiCache.clear(); failWeekBefore = true;
    const partial = await d._fetch('week', '2026-11-30');
    console.log(JSON.stringify({
      day: { up: day.up.slice(0, 13).map(p => p[1]), down: day.down.slice(12, 25).map(p => p[1]), points: day.up.length, hours: day.hours, totals: day.totals },
      week: { bars: week.buckets.length, first: week.buckets[0].label, last: week.buckets.at(-1).label, imp: week.totals.gridImport, partial: week.partial },
      partial: { bars: partial.buckets.length, partial: partial.partial },
      calls: calls.map(c => c.replace(/end_time=[^&]+/, 'end_time=T')),
    }));
  })();
""")
    day = out["day"]
    # One 2 kW reading holds for the hour (12 points of 2 kW), then -3 kW.
    assert day["up"] == [2] * 12 + [0]
    assert day["down"] == [-3] * 12 + [0]
    assert abs(day["totals"]["gridImport"] - 2) < 1e-9
    assert abs(day["totals"]["gridExport"] - 3) < 1e-9
    # Unavailable leaves a gap: 02:00-02:30 has no points.
    assert day["points"] == 24 * 12 - 6 and day["hours"] == 24
    assert out["week"] == {"bars": 7, "first": "2026-11-24", "last": "2026-11-30", "imp": 14.0, "partial": False}
    assert out["partial"] == {"bars": 1, "partial": True}
    assert "history/period/2026-11-29T13:00:00.000Z?end_time=T&filter_entity_id=sensor.grid&minimal_response&no_attributes" in out["calls"]
    assert "power_sync/calendar_history?period=week&end_date=2026-11-29" in out["calls"]


def test_detail_refreshes_today_and_retries_failed_history():
    out = _run_board(r"""
  let now = Date.parse('2026-11-30T02:00:00Z');
  vm.runInContext('Date.now = () => globalThis.__now', context);
  context.__now = now;
  const d = new T.PsDetailDialog();
  d._metric = 'solar'; d._rev = 0;
  d._config = { entities: { solar: 'sensor.solar' } };
  let fail = true; const fetched = [];
  d._hass = { config: { time_zone: 'Australia/Sydney' }, states: {}, callApi: async (method, path) => {
    fetched.push(path.split('?')[0].replace(/\/20.*/, ''));
    if (fail) throw new Error('offline');
    if (path.startsWith('history/period/')) return [[{ entity_id: 'sensor.solar', state: '3', last_changed: '2026-11-29T21:00:00Z' }]];
    return { success: true, time_series: [] };
  } };
  d._invalidate = () => {};
  const el = () => ({ innerHTML: '', contains: () => false, querySelector: () => null });
  const nowEl = el(), histEl = el();
  d.querySelector = sel => (sel === '[data-now]' ? nowEl : sel === '[data-hist]' ? histEl : null);
  d._period = 'day'; d._date = '2026-11-30';
  (async () => {
    await d._load('day|2026-11-30');
    const failed = { retry: d._hist.retry, wait: d._hist.refreshAt - now, error: !!d._hist.error };
    fail = false;
    d._render(); // not due yet: no new request
    const before = fetched.length;
    context.__now = now + 61000;
    d._render(); // due: retries
    await new Promise(r => setTimeout(r, 20));
    const retried = { requests: fetched.length - before, error: !!d._hist.error, rev: d._hist.rev, wait: d._hist.refreshAt - context.__now };
    const timer = !!d._refreshTimer;
    d.disconnectedCallback();
    console.log(JSON.stringify({ failed, retried, timer }));
  })();
""")
    assert out["failed"] == {"retry": True, "wait": 60000, "error": True}
    # Today's successful history refreshes when its 5-minute cache expires.
    assert out["retried"]["requests"] >= 2 and out["retried"]["error"] is False
    assert out["retried"]["rev"] == 2 and out["retried"]["wait"] == 300000
    # A timer wakes the dialog for the refresh even without Home Assistant updates.
    assert out["timer"] is True


def test_detail_marks_limited_calendar_history_incomplete():
    """Codex review on #245: without long-term statistics the calendar API
    answers a month or year with today's row and history_limited."""
    out = _run_board(r"""
  process.env.TZ = 'UTC';
  vm.runInContext(`Date.now = () => ${Date.parse('2026-11-30T03:00:00Z')}`, context);
  const d = new T.PsDetailDialog();
  d._metric = 'home'; d._config = { entities: { home: 'sensor.home' } };
  const message = 'No Home Assistant long-term statistics are available for this period.';
  d._hass = { config: { time_zone: 'UTC' }, states: {}, callApi: async (method, path) => {
    if (path.startsWith('history/period/')) return [];
    return { success: true, history_limited: true, history_message: message,
      time_series: [{ timestamp: '2026-11-30T00:00:00Z', home_consumption: 12000 }] };
  } };
  (async () => {
    const year = await d._fetch('year', '2026-11-30');
    const day = await d._fetch('day', '2026-11-30');
    d._period = 'year'; d._date = '2026-11-30';
    const html = d._histHtml({ key: 'year|2026-11-30', rev: 1, ...year });
    console.log(JSON.stringify({ limited: year.limited, bars: year.buckets.length, home: year.totals.home, dayLimited: day.limited, html }));
  })();
""")
    assert out["limited"].startswith("No Home Assistant long-term statistics")
    assert out["bars"] == 1 and out["home"] == 12
    assert out["dayLimited"]
    assert "History is limited" in out["html"] and "Totals (incomplete)" in out["html"]


def test_controlled_calibration_row_shows_temporary_reserve():
    out = _run_board(r"""
  const on = { attributes: { reserve_override_active: true, override_reserve_percent: 10,
    normal_reserve_percent: 25, drain_target_percent: 10,
    refill_start: '2026-12-03T10:00:00+10:00', refill_end: '2026-12-03T13:25:00+10:00' } };
  const off = { attributes: { reserve_override_active: false } };
  console.log(JSON.stringify({ on: T.psCalibrationReserveNote(on), off: T.psCalibrationReserveNote(off),
    none: T.psCalibrationReserveNote(undefined) }));
""")
    assert out["on"].startswith("Reserve temporarily 10% (normally 25%): draining to 10%, then refill ")
    assert out["off"] == "" and out["none"] == ""


def test_plan_reserve_details_stay_open_across_refreshes():
    """Ticket 484: every plan refresh rebuilt the card and closed the section."""
    out = _run_board(r"""
  const card = new T.PsPlanCard();
  // Like the DOM, assigning innerHTML replaces the <details> element.
  let html = '', details = null;
  Object.defineProperty(card, 'innerHTML', { get: () => html, set: value => {
    html = value;
    const tag = value.match(/<details class="res"([^>]*)>/);
    details = tag ? { open: /\bopen\b/.test(tag[1]) } : null;
  }});
  const svg = { addEventListener() {} };
  card.querySelector = sel => sel === 'details.res' ? details : sel === 'svg.dayline' ? svg : null;
  card._hass = {config: {currency: 'AUD', time_zone: 'UTC'}, states: {}};
  card._config = {entities: {}};
  card._loadHistory = () => {};
  const t = Date.now();
  let data = {enabled: true, schedule: {
    timestamps: [0, 1, 2].map(i => new Date(t + i * 300000).toISOString()),
  }, reserve_visibility: {manual_minimum_percent: 20}};
  card._api = () => data;
  const step = () => { card._render(); return details ? details.open : null; };
  const seen = {initial: step()};
  details.open = true;
  seen.refreshed = step();
  seen.again = step();
  const saved = data;
  data = null;
  seen.loading = step();
  data = saved;
  seen.afterLoading = step();
  details.open = false;
  seen.closed = step();
  console.log(JSON.stringify(seen));
""")
    assert out == {
        "initial": False, "refreshed": True, "again": True,
        "loading": None, "afterLoading": True, "closed": False,
    }


def test_solar_detail_lists_each_string_that_generates():
    """Ticket #394: string production in the Solar popup, without unused inputs."""
    out = _run_board(r"""
  vm.runInContext(`Date.now = () => ${Date.parse('2026-12-02T12:00:00Z')}`, context);
  const p = (state, unit) => ({ state: String(state), attributes: { unit_of_measurement: unit } });
  const pw = (label, power, scan) => ({ state: '400', attributes: { unit_of_measurement: 'V', string_label: label, power_w: power, last_scan: scan } });
  const make = (states, rows, metric = 'solar') => {
    const d = new T.PsDetailDialog();
    d._metric = metric; d._period = 'day'; d._date = '2026-12-02';
    d._config = { entities: { solar: 'sensor.solar', strings: Object.keys(states) } };
    d._hass = { config: { time_zone: 'UTC' }, states: { 'sensor.solar': p(0, 'kW'), ...states }, callApi: async (m, path) => (path.startsWith('history/') && path.includes('pv1') ? rows : path.startsWith('history/') ? [[row('sensor.solar', '2026-12-02T08:00:00Z', 2)]] : { success: true, time_series: [] }) };
    return d;
  };
  const row = (id, t, v) => ({ entity_id: id, state: String(v), last_changed: t });
  const fox = { 'sensor.power_sync_pv1_power': p(1.25, 'kW'), 'sensor.power_sync_pv2_power': p(0, 'kW'), 'sensor.power_sync_pv3_power': p(0, 'kW'), 'sensor.power_sync_pv5_power': p('unknown', 'kW') };
  const rows = [
    [row('sensor.power_sync_pv2_power', '2026-12-02T08:00:00Z', 2), { state: '0', last_changed: '2026-12-02T10:00:00Z' }],
    [row('sensor.power_sync_pv3_power', '2026-12-02T00:00:00Z', 0)],
  ];
  (async () => {
    const d = make(fox, rows);
    const live = d._stringsHtml();
    d._hist = await d._fetch('day', '2026-12-02');
    const withDay = d._stringsHtml();
    T.psApiCache.clear();
    const broken = await make(fox, null)._fetch('day', '2026-12-02');
    const power = make({ 'sensor.a': pw('A', 900, '2026-12-02T11:59:00Z'), 'sensor.b': pw('B', 800, '2026-12-02T09:00:00Z') }, []);
    console.log(JSON.stringify({ live, withDay, kwh: d._hist.strings, hist: d._histHtml({ ...d._hist, totals: { solar: 4 } }), broken: broken.strings,
      powerwall: power._stringsHtml(), none: make({}, [])._stringsHtml(), home: make(fox, rows, 'home')._stringsHtml() }));
  })();
""")
    assert "<dt>PV1</dt><dd>1.25 kW</dd>" in out["live"] and "PV2" not in out["live"]
    # PV2 stopped for the day but did generate; PV3 and PV5 have nothing connected.
    assert "<dt>PV2</dt><dd>0.00 kW</dd>" in out["withDay"]
    assert "PV3" not in out["withDay"] and "PV5" not in out["withDay"]
    assert abs(out["kwh"]["sensor.power_sync_pv2_power"] - 4) < 1e-9
    assert "PV2 generated" in out["hist"] and "PV3 generated" not in out["hist"]
    assert out["broken"] == {}
    assert "<dt>String A</dt><dd>0.90 kW</dd>" in out["powerwall"] and "String B" not in out["powerwall"]
    assert out["none"] == "" and out["home"] == ""


def test_strategy_passes_solar_strings_to_right_now():
    assert _run_strategy(False)["nowEntities"]["strings"] == []
    out = _run_strategy(False, extra_setup="".join(
        f"states['sensor.power_sync_pv{i}_power'] = s({i});" for i in (2, 1)))
    assert out["nowEntities"]["strings"] == [
        "sensor.power_sync_pv1_power", "sensor.power_sync_pv2_power"]


def test_powerwall_solar_strings_come_from_the_paired_site():
    source = STRATEGY_PATH.read_text()
    start = source.index("function _solarStringEntities(")
    fn = source[start:source.index("\nfunction ", start)]
    out = _run(fn + r"""
  const row = (id, entry, uid) => ({ entity_id: id, platform: 'power_sync', config_entry_id: entry, unique_id: uid });
  const rows = [row('binary_sensor.paired', 'x', 'x_paired'), row('sensor.b', 'x', 'x_solar_string_b_voltage'),
    row('sensor.a', 'x', 'x_solar_string_a_voltage'), row('sensor.ac', 'x', 'x_solar_string_a_current'), row('sensor.o', 'y', 'y_solar_string_a_voltage')];
  const states = Object.fromEntries(rows.map(r => [r.entity_id, {}]));
  console.log(JSON.stringify(_solarStringEntities(n => `sensor.power_sync_${n}`, states, () => null, () => 'binary_sensor.paired', rows)));
""")
    assert out == ["sensor.a", "sensor.b"]
