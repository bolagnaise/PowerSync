/**
 * PowerSync dashboard board and native cards.
 *
 * Loaded by power-sync-strategy.js. The strategy decides which cards exist and
 * hands them to <power-sync-board>, which draws every card in the cloud app's
 * skin: a full-width zone (Right now, Optimizer plan) above one to three lanes
 * of movable, hideable cards. Cards without a native renderer fall back to
 * their existing Lovelace card, restyled to match.
 *
 * Native cards render into the board's shadow root (no shadow of their own) so
 * one stylesheet covers every card.
 */

const PS_LAYOUT_KEY = 'power-sync-board-layout-v1';
const PS_HIDDEN_KEY = 'power-sync-board-hidden-v1';
const PS_BATTERY_TARGET_KEY = 'power-sync-battery-target-v1';
const PS_API_TTL_MS = 60_000;
const PS_HISTORY_TTL_MS = 5 * 60_000;
const PS_CONFIRM_MS = 4000;
const PS_NS = 'http://www.w3.org/2000/svg';

// Default order per lane count, from the approved design. Cards that are not
// listed join the shortest lane; listed cards that do not exist are skipped.
const PS_DEFAULT_LAYOUT = {
  wide: ['now', 'plan'],
  3: [
    ['controls', 'pwset', 'optset', 'packs', 'local', 'amber', 'curtail', 'acinv', 'hacs'],
    ['scene', 'ai', 'ev', 'bp48', 'health', 'demand', 'aemo', 'pv'],
    ['tariff', 'today', 'prices', 'fcacc', 'energy', 'sl48', 'status', 'lifetime', 'flow', 'globird', 'covau', 'envelope', 'details'],
  ],
  2: [
    ['controls', 'scene', 'pwset', 'ev', 'optset', 'packs', 'health', 'local', 'amber', 'acinv', 'demand', 'flow', 'covau', 'hacs'],
    ['tariff', 'today', 'ai', 'prices', 'fcacc', 'energy', 'bp48', 'sl48', 'status', 'lifetime', 'curtail', 'pv', 'aemo', 'globird', 'envelope', 'details'],
  ],
  1: [
    ['controls', 'tariff', 'today', 'scene', 'ai', 'ev', 'pwset', 'packs', 'optset', 'prices', 'fcacc', 'energy', 'bp48', 'sl48', 'health', 'status', 'lifetime', 'local', 'amber', 'curtail', 'acinv', 'pv', 'demand', 'aemo', 'flow', 'globird', 'covau', 'envelope', 'details', 'hacs'],
  ],
};

const PS_ICON = {
  grip: '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><circle cx="9" cy="6" r="1.6"/><circle cx="15" cy="6" r="1.6"/><circle cx="9" cy="12" r="1.6"/><circle cx="15" cy="12" r="1.6"/><circle cx="9" cy="18" r="1.6"/><circle cx="15" cy="18" r="1.6"/></svg>',
  refresh: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 4v5h-5"/></svg>',
};

// ─── Styles ──────────────────────────────────────────────────────
// Tokens mirror powersync.cc/app. The board follows Home Assistant's light or
// dark theme through the host's data-theme attribute.
const PS_DARK_TOKENS = `
  --bg: #060a14; --bg-2: #0b1120; --card: #0f1629; --card-hi: #141c35; --card-up: #182040;
  --fg: #e8edf5; --fg-2: #8892a8; --muted: #63708c;
  --blue: #3b82f6; --cyan: #00d4ff; --green: #00e68a; --yellow: #fbbf24; --red: #ff4d6a; --amber: #f59e0b; --purple: #a78bfa;
  --import-fill: #00d4ff1f; --soc-fill: #00e68a14; --past: #ffffff05; --grid-line: #3b82f60f; --hold: #44506e;
  --border: #3b82f624; --border-hi: #3b82f647; --border-subtle: #ffffff0f; --on-accent: #0a0e1a;
  --tint-green: #00e68a12; --tint-amber: #f59e0b14; --tint-red: #ff4d6a14; --tint-cyan: #00d4ff12; --tint-blue: #3b82f614;
  --shadow: 0 1px 3px #0000004d, 0 0 0 1px #3b82f60f;
  --pop: #121a31; --pop-shadow: 0 18px 50px #00000080, 0 2px 8px #00000060; --twilight: #3b4a7a;
  --bg-image: radial-gradient(120% 60% at 50% 0%, #3b82f608 0%, transparent 70%), linear-gradient(#060a14, #080d1a);
  color-scheme: dark;`;
const PS_LIGHT_TOKENS = `
  --bg: #f4f7fb; --bg-2: #edf2f8; --card: #ffffff; --card-hi: #e8eef7; --card-up: #dde7f4;
  --fg: #17243a; --fg-2: #354963; --muted: #485c76;
  --blue: #2878f0; --cyan: #009dcc; --green: #00b86b; --yellow: #d99a00; --red: #ff3158; --amber: #e08600; --purple: #9455ed;
  --import-fill: #009dcc2e; --soc-fill: #00b86b14; --past: #334c700a; --grid-line: #334c701f; --hold: #b8c4d6;
  --border: #334c7038; --border-hi: #334c7066; --border-subtle: #334c701f; --on-accent: #ffffff;
  --tint-green: #00b86b14; --tint-amber: #ef930014; --tint-red: #ff315812; --tint-cyan: #009dcc12; --tint-blue: #2878f012;
  --shadow: 0 1px 4px #1e325014, 0 0 0 1px #334c700a;
  --pop: #ffffff; --pop-shadow: 0 18px 50px #17243a2e, 0 2px 8px #17243a1a; --twilight: #b7c4dc;
  --bg-image: linear-gradient(#f4f7fb, #eaf0f8);
  color-scheme: light;`;

const PS_CSS = `
:host { display: block; ${PS_DARK_TOKENS}
  --r: 10px; --r-lg: 16px;
  --sans: "DM Sans", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  --mono: "JetBrains Mono", ui-monospace, "SF Mono", Menlo, monospace;
  background: var(--bg); background-image: var(--bg-image); color: var(--fg);
  font-family: var(--sans); font-size: 15px; line-height: 1.5; -webkit-font-smoothing: antialiased;
  min-height: 100%;
}
:host([data-theme="light"]) { ${PS_LIGHT_TOKENS} }
* { box-sizing: border-box; }
[hidden] { display: none !important; }
.wrap { max-width: 1440px; margin: 0 auto; padding: 18px 16px 48px; display: flex; flex-direction: column; gap: 16px; }
.num { font-family: var(--mono); font-variant-numeric: tabular-nums; letter-spacing: -0.01em; }
button { font: inherit; color: inherit; }
:focus-visible { outline: 2px solid var(--cyan); outline-offset: 2px; border-radius: 6px; }
h1, h2, h3, p, dl { margin: 0; }

.top { display: flex; align-items: center; gap: 10px 14px; flex-wrap: wrap; padding-bottom: 4px; }
.brand b { font-size: 19px; font-weight: 600; color: var(--cyan); letter-spacing: -0.01em; }
.live { display: flex; align-items: center; gap: 8px; font-size: 13px; color: var(--fg-2); }
.live i { width: 7px; height: 7px; border-radius: 50%; background: var(--green); box-shadow: 0 0 0 3px #00e68a22; }
.live.stale i { background: var(--amber); box-shadow: 0 0 0 3px #f59e0b22; }
.tools { display: flex; flex-wrap: wrap; gap: 8px; margin-left: auto; align-items: center; }
.tbtn { border: 1px solid var(--border); background: var(--card); border-radius: 8px; padding: 6px 11px; font-size: 13px; font-weight: 500; cursor: pointer; color: var(--fg); }
.tbtn:hover { border-color: var(--border-hi); }
.tbtn[aria-pressed="true"] { border-color: var(--cyan); color: var(--cyan); background: var(--tint-cyan); }
.custom-hint { font-size: 13px; color: var(--fg-2); padding: 10px 14px; border-radius: var(--r); background: var(--tint-cyan); border: 1px solid #00d4ff33; }

.board { display: flex; flex-direction: column; gap: 16px; }
.zone-wide { display: flex; flex-direction: column; gap: 16px; }
.zone-wide:empty { display: none; }
.lanes { display: grid; grid-template-columns: repeat(var(--lanes, 3), minmax(0, 1fr)); gap: 16px; align-items: start; }
.lane { display: flex; flex-direction: column; gap: 16px; min-width: 0; min-height: 40px; }

.card { background: var(--card); border: 1px solid var(--border); border-radius: var(--r-lg); box-shadow: var(--shadow); padding: 18px; display: flex; flex-direction: column; gap: 14px; min-width: 0; position: relative; }
.card-b { display: flex; flex-direction: column; gap: 14px; min-width: 0; }
.card-b > ps-card-body, .card-b > [data-native] { display: flex; flex-direction: column; gap: 14px; min-width: 0; }
.card-h { display: flex; align-items: baseline; gap: 6px 12px; flex-wrap: wrap; }
.card-h h2 { font-size: 16px; font-weight: 600; letter-spacing: -0.01em; }
.card-h .meta { font-size: 12.5px; color: var(--muted); }
.card-h .act { margin-left: auto; display: flex; gap: 6px; align-items: center; }
.icon-btn { border: 1px solid var(--border); background: var(--bg-2); border-radius: 8px; width: 30px; height: 30px; display: grid; place-items: center; cursor: pointer; color: var(--fg-2); }
.icon-btn:hover { color: var(--fg); border-color: var(--border-hi); }
.icon-btn svg { width: 16px; height: 16px; }
.hint { color: var(--muted); font-size: 13px; }
.empty { color: var(--muted); font-size: 13.5px; }
.kv { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 8px 16px; font-size: 14px; align-items: baseline; }
.kv dt { color: var(--fg-2); margin: 0; }
.kv dd { margin: 0; text-align: right; font-family: var(--mono); font-variant-numeric: tabular-nums; }
.kv dd.ok { color: var(--green); }
.kv dd.warn { color: var(--amber); }
.kv dd.txt { font-family: var(--sans); }
.stat-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 14px 18px; }
.stat { display: flex; flex-direction: column; gap: 1px; min-width: 0; }
.stat .k { font-size: 13px; color: var(--fg-2); }
.stat .v { font-size: 22px; font-weight: 500; font-family: var(--mono); font-variant-numeric: tabular-nums; letter-spacing: -0.01em; }
.stat .v small { font-size: 13px; color: var(--muted); margin-left: 3px; font-weight: 400; }
.stat .s { font-size: 12.5px; color: var(--muted); }
.callout { padding: 10px 12px; border-radius: var(--r); font-size: 13px; display: flex; flex-direction: column; gap: 2px; border: 1px solid; }
.callout b { font-weight: 600; }
.callout.amber { background: var(--tint-amber); border-color: #f59e0b44; } .callout.amber b { color: var(--amber); }
.callout.cyan { background: var(--tint-cyan); border-color: #00d4ff33; } .callout.cyan b { color: var(--cyan); }
.callout.green { background: var(--tint-green); border-color: #00e68a33; } .callout.green b { color: var(--green); }
.callout.red { background: var(--tint-red); border-color: #ff4d6a44; } .callout.red b { color: var(--red); }
.callout span { color: var(--fg-2); }
.more { display: inline-flex; align-items: center; gap: 6px; margin: -5px 0; padding: 5px 0; font: inherit; color: inherit; text-align: left; background: none; border: 0; cursor: pointer; }
.more:hover { color: var(--fg); }
.more:focus-visible { outline: 2px solid var(--cyan); outline-offset: 0; border-radius: 4px; }
.more .chev { color: var(--muted); line-height: 1; }
.kv dd[data-detail] { cursor: pointer; }
.legend { display: flex; flex-wrap: wrap; gap: 6px 14px; font-size: 12.5px; color: var(--fg-2); }
.legend span { display: inline-flex; align-items: center; gap: 6px; }
.legend i { width: 14px; height: 8px; border-radius: 2px; background: var(--c); display: inline-block; }
.legend i.line { height: 2px; border-radius: 1px; }
.legend i.dash { height: 0; border-top: 2px dashed var(--c); background: none; }
svg.chart { display: block; width: 100%; height: 170px; }
svg.chart text { font-family: var(--mono); font-size: 10.5px; fill: var(--muted); }

.cust-bar { display: none; align-items: center; gap: 6px; flex-wrap: wrap; margin: -6px -6px 0; padding: 6px; border-radius: 10px; background: var(--bg-2); border: 1px dashed var(--border-hi); }
.board.customizing .cust-bar { display: flex; }
.board.customizing .card-b { pointer-events: none; user-select: none; }
.cust-bar .grip { cursor: grab; touch-action: none; display: inline-flex; align-items: center; gap: 6px; border: 0; background: none; color: var(--fg-2); font-size: 13px; padding: 4px 6px; border-radius: 6px; }
.cust-bar .grip:active { cursor: grabbing; }
.cust-bar .grip svg { width: 16px; height: 16px; }
.cust-bar .ttl { font-size: 13px; font-weight: 600; }
.cust-bar .sp { flex: 1; }
.cust-bar .mv { width: 28px; height: 28px; border: 1px solid var(--border); background: var(--card); border-radius: 7px; cursor: pointer; color: var(--fg-2); font-size: 13px; }
.cust-bar .mv:disabled { opacity: .35; cursor: default; }
.cust-bar .hide { border: 1px solid var(--border); background: var(--card); border-radius: 7px; cursor: pointer; padding: 4px 10px; font-size: 12.5px; font-weight: 600; }
.cust-bar .hide:disabled { opacity: .4; cursor: not-allowed; }
.card.is-hidden { opacity: .55; border-style: dashed; }
.card.is-hidden .cust-bar .hide { color: var(--cyan); border-color: var(--cyan); }
.card.dragging { position: fixed; z-index: 50; pointer-events: none; box-shadow: 0 20px 50px #0008; opacity: .95; margin: 0; }
.placeholder { border: 2px dashed var(--cyan); border-radius: var(--r-lg); background: var(--tint-cyan); }

/* Legacy Lovelace cards inside the new chrome */
.card-b.legacy {
  --ha-card-background: transparent; --card-background-color: var(--card); --ha-card-box-shadow: none;
  --ha-card-border-width: 0; --ha-card-border-radius: 0; --ha-card-border-color: transparent;
  --primary-text-color: var(--fg); --secondary-text-color: var(--fg-2); --disabled-text-color: var(--muted);
  --primary-color: var(--cyan); --accent-color: var(--cyan); --divider-color: var(--border-subtle);
  --state-icon-color: var(--fg-2); --paper-item-icon-color: var(--fg-2);
  --mdc-theme-primary: var(--cyan); --primary-background-color: var(--bg-2); --secondary-background-color: var(--bg-2);
  --ha-font-family-body: var(--sans); --mdc-typography-font-family: var(--sans); --paper-font-body1_-_font-family: var(--sans);
  margin: -4px -16px -16px;
}
.card.own-header .card-b.legacy { margin-top: -18px; }

/* Right now */
.now-grid { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 28px; align-items: center; }
.mode { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; font-size: 13px; color: var(--fg-2); margin-bottom: 10px; }
.pill { border: 1px solid; padding: 2px 10px; border-radius: 999px; font-weight: 500; font-size: 13px; }
.pill.mon { color: var(--cyan); border-color: #00d4ff44; background: var(--tint-cyan); }
.pill.on { color: var(--green); border-color: #00e68a44; background: var(--tint-green); }
.pill.off { color: var(--fg-2); border-color: var(--border); background: var(--bg-2); }
.pill.override { color: var(--amber); border-color: #f59e0b55; background: var(--tint-amber); }
.now-grid h1 { font-size: clamp(26px, 3vw, 40px); line-height: 1.12; font-weight: 600; letter-spacing: -0.025em; max-width: 24ch; text-wrap: balance; }
.now-grid p.lead { margin-top: 12px; color: var(--fg-2); font-size: 16.5px; max-width: 62ch; text-wrap: pretty; }
.now-grid p.lead .num { color: var(--fg); }
.gauge { display: grid; grid-template-columns: auto auto; gap: 18px; align-items: end; }
.cell { position: relative; width: 68px; height: 170px; border-radius: 17px; border: 1.5px solid var(--border-hi); background: var(--bg-2); overflow: hidden; }
.cell .low { position: absolute; left: 0; right: 0; bottom: 0; background: repeating-linear-gradient(-45deg, #ff4d6a33 0 3px, transparent 3px 7px); }
.cell .fill { position: absolute; left: 0; right: 0; bottom: 0; background: linear-gradient(to top, #00e68acc, #00e68a88); transition: height .6s; }
.cell .fill::after { content: ""; position: absolute; inset: 0 0 auto; height: 2px; background: var(--green); }
.cell .res { position: absolute; left: 0; right: 0; border-top: 1.5px dashed var(--fg); opacity: .55; }
.gauge-read { display: flex; flex-direction: column; gap: 3px; }
.gauge-read .soc { font-size: 48px; line-height: 1; font-weight: 600; color: var(--green); }
.gauge-read .soc small { font-size: 20px; color: var(--fg-2); font-weight: 400; margin-left: 2px; }
.gauge-read span { font-size: 13px; color: var(--fg-2); }
.gauge-read span b { font-weight: 500; color: var(--fg); }
.power { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; padding-top: 4px; }
.read { display: flex; flex-direction: column; gap: 1px; min-width: 0; }
.read .k { font-size: 13px; color: var(--fg-2); display: flex; align-items: center; gap: 7px; }
.read .k::before { content: ""; flex: none; width: 8px; height: 8px; border-radius: 2px; background: var(--c); }
button.read { box-sizing: border-box; margin: 0; padding: 10px 12px; font: inherit; color: inherit; text-align: left; background: var(--bg-2); border: 1px solid var(--border-subtle); border-radius: 14px; cursor: pointer; transition: border-color .15s, background .15s; }
button.read:hover { border-color: var(--border-hi); background: var(--card-hi); }
button.read:focus-visible { outline: 2px solid var(--cyan); outline-offset: 2px; }
.read .k .lbl { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.read .k .chev { flex: none; color: var(--muted); font-size: 16px; line-height: 1; }
.read .v { font-size: 28px; font-weight: 500; color: var(--c); line-height: 1.15; }
.read .v small { font-size: 14px; color: var(--muted); margin-left: 3px; font-weight: 400; }
.read.zero .v { color: var(--muted); }
.read .s { font-size: 13px; color: var(--muted); }
.read.active .s { color: var(--c); }
.balance { grid-column: 1 / -1; display: grid; grid-template-columns: 40px minmax(0, 1fr); gap: 6px 12px; align-items: center; font-size: 12px; color: var(--muted); }
.bar { display: flex; height: 8px; border-radius: 4px; overflow: hidden; gap: 2px; background: var(--border-subtle); }
.bar span { background: var(--c); }

/* Right now: today's weather */
.now-top { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-bottom: 10px; }
.now-top .mode { margin-bottom: 0; flex: 1 1 auto; min-width: 0; }
.wx { position: relative; margin-left: auto; }
.wx-chip { display: inline-flex; align-items: center; gap: 7px; border: 1px solid var(--border); background: var(--bg-2); color: var(--fg); border-radius: 999px; padding: 3px 11px 3px 6px; font: inherit; font-size: 13px; cursor: pointer; white-space: nowrap; }
.wx-chip:hover, .wx-chip[aria-expanded="true"] { border-color: var(--border-hi); background: var(--card-hi); }
.wx-chip:focus-visible, .wx-close:focus-visible { outline: 2px solid var(--cyan); outline-offset: 2px; }
.wx-chip svg { width: 20px; height: 20px; flex: none; }
.wx-chip .hl { color: var(--fg-2); }
.wx-chip .hl b { color: var(--fg); font-weight: 500; }
.wx-pop { position: absolute; top: calc(100% + 8px); right: 0; z-index: 20; width: 340px; max-width: calc(100vw - 48px); background: var(--pop); border: 1px solid var(--border-hi); border-radius: 14px; box-shadow: var(--pop-shadow); padding: 14px 16px 12px; display: flex; flex-direction: column; gap: 14px; text-align: left; }
.wx-pop[hidden] { display: none; }
.wx-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; }
.wx-head .day { font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: .06em; }
.wx-head .cond { font-size: 16px; font-weight: 600; }
.wx-location { font-size: 12px; color: var(--muted); overflow-wrap: anywhere; }
.wx-close { border: 0; background: none; color: var(--fg-2); cursor: pointer; width: 28px; height: 28px; border-radius: 7px; font-size: 18px; line-height: 1; }
.wx-close:hover { background: var(--bg-2); color: var(--fg); }
.wx-stats { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; }
.wx-stat { background: var(--bg-2); border: 1px solid var(--border-subtle); border-radius: var(--r); padding: 8px 10px; display: flex; flex-direction: column; gap: 1px; min-width: 0; }
.wx-stat .k { font-size: 11.5px; color: var(--fg-2); }
.wx-stat .v { font-size: 19px; font-weight: 500; line-height: 1.2; white-space: nowrap; }
.wx-stat .v small { font-size: 12px; color: var(--muted); font-weight: 400; margin-left: 1px; }
.wx-stat .s { font-size: 11.5px; color: var(--muted); }
.wx-stat.miss .v { color: var(--muted); }
.wx-stat .hi { color: var(--amber); } .wx-stat .lo { color: var(--cyan); } .wx-stat .sep { color: var(--muted); margin: 0 3px; }
.wx-sec { display: flex; flex-direction: column; gap: 6px; }
.wx-sec .h { display: flex; justify-content: space-between; gap: 8px; font-size: 12.5px; color: var(--fg-2); }
.wx-sec .h b { color: var(--fg); font-weight: 500; }
.wx-clouds { display: grid; grid-auto-flow: column; grid-auto-columns: 1fr; gap: 2px; height: 34px; align-items: end; }
.wx-clouds span { background: var(--fg-2); opacity: .55; border-radius: 2px 2px 0 0; min-height: 2px; }
.wx-clouds span.now { background: var(--cyan); opacity: 1; }
.wx-clouds-x { display: flex; justify-content: space-between; font-family: var(--mono); font-size: 10.5px; color: var(--muted); }
svg.wx-arc { width: 100%; height: auto; display: block; }
svg.wx-arc text { font-family: var(--mono); font-size: 10.5px; fill: var(--muted); }
svg.wx-arc text.strong { fill: var(--fg); font-weight: 500; }
.wx-foot { display: flex; justify-content: space-between; gap: 8px; font-size: 11.5px; color: var(--muted); border-top: 1px solid var(--border-subtle); padding-top: 8px; min-width: 0; }
.wx-foot code { font-family: var(--mono); font-size: 11px; overflow-wrap: anywhere; }

/* Optimizer plan */
.chips { display: flex; flex-wrap: wrap; gap: 6px; }
.chip { display: inline-flex; gap: 6px; align-items: baseline; font-size: 13px; padding: 4px 10px; border-radius: 8px; background: var(--bg-2); border: 1px solid var(--border-subtle); }
.chip span { color: var(--muted); }
.chip b { font-weight: 500; }
.chip.cy b { color: var(--cyan); } .chip.gr b { color: var(--green); } .chip.pu b { color: var(--purple); } .chip.rd b { color: var(--red); } .chip.am b { color: var(--amber); }
.scrub { display: grid; grid-template-columns: repeat(6, auto); justify-content: start; gap: 4px 26px; padding: 10px 14px; border-radius: var(--r); background: var(--bg-2); border: 1px solid var(--border-subtle); font-size: 13px; color: var(--fg-2); }
.scrub div { display: flex; flex-direction: column; min-width: 0; }
.scrub b { font-family: var(--mono); font-variant-numeric: tabular-nums; font-weight: 500; font-size: 15px; color: var(--fg); white-space: nowrap; }
.scrub .actv { font-family: var(--sans); font-weight: 600; }
svg.dayline { display: block; width: 100%; height: 300px; touch-action: pan-y; cursor: crosshair; }
svg.dayline text { font-family: var(--mono); font-size: 11px; fill: var(--muted); }
svg.dayline text.day-lbl, svg.dayline text.row-lbl { font-family: var(--sans); font-size: 11.5px; fill: var(--fg-2); }
svg.dayline text.lbl-now { fill: var(--fg); font-weight: 600; font-family: var(--sans); font-size: 12px; }
.plan-foot { display: grid; grid-template-columns: minmax(0, 1.4fr) minmax(0, 1fr); gap: 16px; align-items: start; }
.windows { display: flex; flex-direction: column; gap: 8px; }
.win { display: grid; grid-template-columns: auto minmax(0, 1fr) auto; gap: 4px 14px; align-items: center; padding: 10px 12px; border-radius: var(--r); background: var(--bg-2); border: 1px solid var(--border-subtle); }
.win .tag { font-size: 12px; font-weight: 600; color: var(--green); background: var(--tint-green); border: 1px solid #00e68a33; padding: 3px 9px; border-radius: 7px; }
.win .tag.export { color: var(--red); background: var(--tint-red); border-color: #ff4d6a44; }
.win .tag.solar { color: var(--yellow); background: var(--tint-amber); border-color: #fbbf2444; }
.win b { font-weight: 600; font-family: var(--mono); font-variant-numeric: tabular-nums; }
.win .d { font-size: 12.5px; color: var(--fg-2); }
.win .c { text-align: right; font-family: var(--mono); font-size: 13px; }
.win .c small { display: block; color: var(--muted); font-size: 11.5px; font-family: var(--sans); }
details.res { border-radius: var(--r); background: var(--bg-2); border: 1px solid var(--border-subtle); padding: 10px 14px; }
details.res summary { cursor: pointer; font-size: 14px; font-weight: 500; }
details.res .kv { margin-top: 10px; font-size: 13px; }

/* Controls and settings */
.chipsel { display: flex; flex-wrap: wrap; gap: 6px; }
.chipsel button { border: 1px solid var(--border); background: var(--bg-2); border-radius: 8px; padding: 6px 11px; cursor: pointer; font-family: var(--mono); font-size: 13px; color: var(--fg-2); }
.chipsel button[aria-pressed="true"] { border-color: var(--cyan); color: var(--cyan); background: var(--tint-cyan); }
.field { display: flex; flex-direction: column; gap: 8px; }
.field > .lab { font-size: 13px; color: var(--fg-2); }
.actions { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
.btn { border-radius: var(--r); padding: 10px 12px; font-weight: 600; cursor: pointer; border: 1px solid transparent; font-size: 14px; }
.btn.primary { background: linear-gradient(180deg, #4f8ff8, #3b74e6); color: #fff; box-shadow: 0 6px 20px #3b82f633; }
.btn.amber { background: transparent; border-color: #f59e0b80; color: var(--amber); }
.btn.quiet { background: var(--bg-2); border-color: var(--border); color: var(--fg); }
.btn.danger { background: var(--tint-red); border-color: #ff4d6a55; color: var(--red); }
.btn.full { grid-column: 1 / -1; }
.btn.confirming { outline: 2px solid var(--amber); outline-offset: 1px; }
.btn:hover { filter: brightness(1.08); }
.btn:disabled { opacity: .45; cursor: not-allowed; filter: none; }
.seg { display: grid; grid-template-columns: repeat(var(--n, 3), 1fr); background: var(--card); border: 1px solid var(--border); border-radius: var(--r); padding: 3px; gap: 2px; }
.seg button { border: 0; background: none; padding: 6px 8px; border-radius: 7px; cursor: pointer; font-size: 13px; color: var(--fg-2); min-width: 0; }
.seg button[aria-pressed="true"] { background: var(--cyan); color: var(--on-accent); font-weight: 600; }
.seg button:hover:not([aria-pressed="true"]) { color: var(--fg); }
.pick { border: 1px solid var(--border); background: var(--bg-2); color: var(--fg); border-radius: 8px; padding: 6px 10px; font: inherit; font-size: 13.5px; max-width: 60%; }
.row2 { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.row2 .lab { font-size: 14px; min-width: 0; }
.row2 .lab small { display: block; color: var(--muted); font-size: 12.5px; }
.stepper { display: inline-flex; align-items: center; border: 1px solid var(--border); border-radius: 8px; overflow: hidden; flex: none; }
.stepper button { width: 30px; height: 30px; border: 0; background: var(--bg-2); cursor: pointer; font-size: 16px; }
.stepper button:disabled { opacity: .35; cursor: default; }
.timing-input { width: 4.5em; min-width: 0; padding: 7px; border: 1px solid var(--border); border-radius: 6px; background: var(--bg-2); color: var(--fg); font: inherit; text-align: center; }
.timing-input.clock { width: 7em; }
.timing-editor { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.timing-label { font-size: 12px; color: var(--muted); }
.timing-summary { color: var(--fg-2); font-size: 13px; }
.stepper output { min-width: 64px; text-align: center; font-family: var(--mono); font-size: 14px; }
.power-limit { display: flex; flex-direction: column; gap: 8px; }
.power-limit output { flex: none; font-size: 14px; }
.power-limit input { width: 100%; min-width: 0; height: 32px; margin: 0; accent-color: var(--cyan); cursor: pointer; }
.power-limit input:disabled { opacity: .45; cursor: default; }
.switch { position: relative; width: 44px; height: 26px; border-radius: 13px; border: 0; background: var(--hold); cursor: pointer; flex: none; transition: background .2s; }
.switch::after { content: ""; position: absolute; top: 3px; left: 3px; width: 20px; height: 20px; border-radius: 50%; background: #fff; transition: transform .2s; }
.switch[aria-checked="true"] { background: var(--green); }
.switch[aria-checked="true"]::after { transform: translateX(18px); }
.switch:disabled { opacity: .45; cursor: not-allowed; }
.switch-list { display: flex; flex-direction: column; gap: 12px; }
.row2 .lab small.req, .opt-goal small.req { color: var(--amber); }
.row2 .lab small.note, .opt-goal small.note { color: var(--fg-2); }

/* Optimiser settings */
.opt-status { font-size: 14px; font-weight: 600; }
.opt-section { display: flex; flex-direction: column; gap: 10px; padding-top: 14px; border-top: 1px solid var(--border-subtle); }
.opt-h { font-size: 13px; font-weight: 600; color: var(--fg-2); }
.opt-goals { display: grid; gap: 8px; }
.opt-goal { display: flex; flex-direction: column; gap: 2px; width: 100%; text-align: left; padding: 10px 12px; border: 1px solid var(--border); border-radius: var(--r); background: var(--bg-2); color: var(--fg); cursor: pointer; }
.opt-goal:hover:not(:disabled) { border-color: var(--border-hi); }
.opt-goal[aria-pressed="true"] { border-color: #00e68a66; background: var(--tint-green); cursor: default; }
.opt-goal:disabled { opacity: .45; cursor: not-allowed; }
.opt-goal-t { display: flex; align-items: center; gap: 8px; font-size: 14px; font-weight: 600; }
.opt-goal-t .pill { font-size: 11.5px; padding: 0 8px; }
.opt-goal small { display: block; color: var(--muted); font-size: 12.5px; }


/* The native dialog stays inside the board shadow root and shares its tokens. */
.settings-open { display: block; text-align: left; border: 0; padding: 0; flex: 1; background: transparent; color: var(--fg); font-family: inherit; cursor: pointer; }
.settings-open:hover { color: var(--cyan); }
.settings-open:focus-visible { outline: 2px solid var(--cyan); outline-offset: 5px; border-radius: 4px; }
.settings-chevron { color: var(--muted); margin-left: 8px; }
.settings-dialog { box-sizing: border-box; width: min(560px, calc(100vw - 32px)); max-height: calc(100dvh - 32px); overflow-y: auto; padding: 24px; border: 1px solid var(--border-hi); border-radius: var(--r-lg); background: var(--card); color: var(--fg); font: 14px/1.5 var(--sans); box-shadow: var(--shadow); color-scheme: inherit; }
.settings-dialog[open] { display: flex; flex-direction: column; }
.settings-dialog [data-body] { overflow-y: auto; min-height: 0; padding: 4px; margin: -4px; }
.settings-dialog header, .settings-dialog footer, .settings-dialog > .hint { flex-shrink: 0; }
.settings-dialog::backdrop { background: #060a14b8; backdrop-filter: blur(5px); }
.settings-dialog header { display: flex; align-items: center; justify-content: space-between; gap: 16px; }
.settings-dialog h2 { margin: 0; color: var(--fg); font-size: 20px; font-weight: 600; }
.settings-dialog header .btn { font-size: 22px; line-height: 1; padding: 8px 12px; }
.settings-dialog .hint, .settings-dialog small { color: var(--muted); }
.settings-dialog small { display: block; font-size: 12.5px; }
.settings-fields { display: flex; flex-direction: column; gap: 20px; margin-top: 20px; }
.settings-group { display: flex; flex-direction: column; gap: 16px; margin: 0; padding: 0; border: 0; }
.settings-group legend { padding: 0 0 4px; color: var(--muted); font-size: 12.5px; font-weight: 600; letter-spacing: .04em; text-transform: uppercase; }
.settings-dialog .pick { box-sizing: border-box; width: 100%; max-width: 100%; padding: 10px 12px; font-family: var(--mono); }
.settings-dialog footer { display: flex; justify-content: flex-end; gap: 10px; margin-top: 24px; }
.settings-dialog .settings-error { color: var(--red); background: var(--tint-red); padding: 10px 12px; border-radius: var(--r); }
.settings-checkbox { appearance: none; position: relative; width: 44px; height: 26px; margin: 0; border: 0; border-radius: 13px; background: var(--hold); cursor: pointer; flex: none; }
.settings-checkbox::after { content: ""; position: absolute; top: 3px; left: 3px; width: 20px; height: 20px; border-radius: 50%; background: #fff; }
.settings-checkbox:checked { background: var(--green); }
.settings-checkbox:checked::after { transform: translateX(18px); }
.settings-dialog :focus-visible { outline: 2px solid var(--cyan); outline-offset: 3px; }
.settings-dialog :disabled { opacity: .45; cursor: wait; }
.detail-dialog { width: min(640px, calc(100vw - 32px)); }
.detail-dialog[open] { gap: 16px; }
.detail-dialog [data-hist] { display: flex; flex-direction: column; gap: 14px; }
.detail-dialog section { display: flex; flex-direction: column; gap: 10px; }
.detail-dialog h3 { margin: 0; display: flex; justify-content: space-between; align-items: baseline; gap: 12px; font-size: 15px; font-weight: 600; color: var(--fg); }
.detail-dialog h3 .meta { font-size: 12.5px; font-weight: 400; color: var(--muted); }
.detail-dialog .stat-grid { grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); }
.detail-dialog .stat .v small { display: inline; font-size: 13px; }
.detail-dialog .date-row { display: grid; grid-template-columns: 40px minmax(0, 1fr) 40px; align-items: center; gap: 12px; text-align: center; font-weight: 500; }
.detail-dialog .date-row button { height: 36px; border: 1px solid var(--border); border-radius: 9px; background: var(--card); color: var(--fg-2); font-size: 20px; line-height: 1; cursor: pointer; }
.detail-dialog .date-row button:disabled { opacity: .35; cursor: default; }
.detail-dialog .links { display: flex; flex-direction: column; gap: 8px; }
.detail-dialog .link { display: flex; align-items: center; justify-content: space-between; gap: 12px; width: 100%; padding: 10px 12px; border: 1px solid var(--border); border-radius: var(--r); background: var(--bg-2); color: var(--fg); font: inherit; text-align: left; cursor: pointer; }
.detail-dialog .link:hover { border-color: var(--border-hi); }
.detail-dialog .link > span:last-child { color: var(--muted); font-size: 18px; }
.detail-dialog .empty { color: var(--muted); margin: 0; padding: 24px 0; text-align: center; }
@media (max-width: 480px) { .settings-dialog { padding: 18px; } .settings-dialog footer .btn { flex: 1; } }

/* Tariff */
.tou-ribbon { display: flex; height: 22px; border-radius: 6px; overflow: hidden; position: relative; }
.tou-ribbon span { background: var(--c); }
.tou-ribbon .now-tick { position: absolute; top: 0; bottom: 0; width: 2px; background: var(--fg); }
.tou-axis { display: flex; justify-content: space-between; font-family: var(--mono); font-size: 11px; color: var(--muted); margin-top: -8px; }
.prow { display: grid; grid-template-columns: 10px minmax(0,1fr) 54px 54px; align-items: center; gap: 10px; padding: 7px 10px; border-radius: 8px; font-size: 13.5px; }
.prow.now { background: var(--bg-2); box-shadow: inset 0 0 0 1px var(--border); }
.prow i { width: 10px; height: 10px; border-radius: 3px; background: var(--c); }
.prow .n b { font-weight: 500; }
.prow .n span { display: block; color: var(--muted); font-size: 12px; font-family: var(--mono); }
.prow .i, .prow .e { text-align: right; font-family: var(--mono); font-variant-numeric: tabular-nums; }
.prow .e { color: var(--red); }
.phead { font-size: 12px; color: var(--muted); padding-block: 0; }
.phead span:nth-child(n+3) { text-align: right; }

.chart-interaction { position: relative; min-width: 0; }
.graph-tooltip { position: absolute; top: 8px; z-index: 5; pointer-events: none; max-width: 100%; box-sizing: border-box; padding: 9px 12px; border: 1px solid var(--border-hi); border-radius: 8px; background: var(--card-up); color: var(--fg); box-shadow: 0 4px 16px #0005; font-size: 12px; }
.graph-tooltip[hidden] { display: none; }
.graph-tooltip > b { display: block; margin-bottom: 5px; }
.graph-tooltip > div { display: flex; justify-content: space-between; gap: 16px; }
.graph-tooltip strong { font-family: var(--mono); white-space: nowrap; }
.toast { position: fixed; left: 50%; bottom: 20px; transform: translate(-50%, 20px); background: var(--card-up); color: var(--fg); border: 1px solid var(--border-hi); padding: 10px 16px; border-radius: var(--r); font-size: 14px; opacity: 0; pointer-events: none; transition: opacity .2s, transform .2s; box-shadow: 0 10px 30px #0006; max-width: calc(100% - 32px); z-index: 60; }
.toast.show { opacity: 1; transform: translate(-50%, 0); }

@media (prefers-reduced-motion: reduce) { .cell .fill { transition: none; } }
@media (max-width: 1100px) { .plan-foot { grid-template-columns: 1fr; } }
@media (max-width: 760px) {
  .now-grid { grid-template-columns: 1fr; gap: 20px; }
  .gauge { justify-self: start; }
  .cell { width: 56px; height: 130px; }
  .gauge-read .soc { font-size: 40px; }
  .power { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .scrub { grid-template-columns: repeat(3, auto); gap: 8px 18px; }
  svg.dayline { height: 260px; }
  .tools { margin-left: 0; }
  .wx-chip .hl { display: none; }
  .now-top { position: relative; }
  .wx { position: static; }
  .wx-pop { left: 0; right: 0; width: auto; max-width: none; padding: 12px 12px 10px; }
  .wx-stats { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .wx-stat:first-child { grid-column: 1 / -1; flex-direction: row; flex-wrap: wrap; align-items: baseline; gap: 2px 10px; }
}

.control-group{margin:14px 0;border:1px solid var(--border);border-radius:12px;overflow:hidden}
.control-group>summary{position:relative;display:flex;flex-direction:column;justify-content:center;gap:5px;min-height:80px;box-sizing:border-box;padding:16px 80px 16px 16px;cursor:pointer;list-style:none;font-weight:600}
.control-group>summary::-webkit-details-marker{display:none}
.control-group>summary::after{content:'Show';position:absolute;right:16px;top:50%;transform:translateY(-50%);color:var(--cyan);font-size:13px}
.control-group[open]>summary::after{content:'Hide'}
.control-group>summary small{font-size:13px;font-weight:400;color:var(--fg-2);line-height:1.5}
.control-group>summary:focus-visible{outline:2px solid var(--cyan);outline-offset:-3px;border-radius:12px}
.control-group-body{padding:16px;border-top:1px solid var(--border)}

`;

// ─── Shared helpers ──────────────────────────────────────────────

const psEsc = (value) => String(value ?? '').replace(/[&<>"']/g, ch => (
  { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]
));

function psStore(key, fallback) {
  try {
    const raw = window.localStorage.getItem(key);
    return raw == null ? fallback : JSON.parse(raw);
  } catch (_) { return fallback; }
}
function psStoreSet(key, value) {
  try { window.localStorage.setItem(key, JSON.stringify(value)); } catch (_) { /* private mode */ }
}
function psStoreDel(key) {
  try { window.localStorage.removeItem(key); } catch (_) { /* private mode */ }
}

function psState(hass, id) {
  return id ? hass?.states?.[id] : undefined;
}
function psAvailable(hass, id) {
  const s = psState(hass, id);
  return !!s && s.state !== 'unavailable' && s.state !== 'unknown';
}
function psNum(hass, id) {
  const s = psState(hass, id);
  if (!s) return NaN;
  const n = Number(s.state);
  return Number.isFinite(n) ? n : NaN;
}
// Power in kW, whatever unit the sensor reports.
function psKw(hass, id) {
  const n = psNum(hass, id);
  if (!Number.isFinite(n)) return NaN;
  const unit = String(psState(hass, id)?.attributes?.unit_of_measurement || '').toLowerCase();
  if (unit === 'w') return n / 1000;
  if (unit === 'mw') return n * 1000;
  return n;
}
// Home load for display. When the EV-adjusted value is withheld because a
// car's charging state is unknown (normalization_quality "incomplete"), show
// the measured house load instead (it may include the car).
// The sensor itself stays unknown, so optimizer load history is unaffected.
function psHomeLoad(hass, id) {
  const kw = psKw(hass, id);
  if (Number.isFinite(kw)) return { kw, mayIncludeEv: false };
  const a = psState(hass, id)?.attributes || {};
  const raw = typeof a.raw_home_load_kw === 'number' ? a.raw_home_load_kw : NaN;
  return a.normalization_quality === 'incomplete' && Number.isFinite(raw) && raw >= 0
    ? { kw: raw, mayIncludeEv: true } : { kw: NaN, mayIncludeEv: false };
}
// Energy in kWh, whatever unit the sensor reports.
function psKwh(hass, id) {
  const n = psNum(hass, id);
  if (!Number.isFinite(n)) return NaN;
  const unit = String(psState(hass, id)?.attributes?.unit_of_measurement || '').toLowerCase();
  if (unit === 'wh') return n / 1000;
  if (unit === 'mwh') return n * 1000;
  return n;
}
function psPercent(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return NaN;
  return n <= 1 ? n * 100 : n;
}
// PowerSync price sensors report the major unit per kWh; charts use cents.
function psMinor(hass, id) {
  const n = psNum(hass, id);
  if (!Number.isFinite(n)) return NaN;
  const unit = String(psState(hass, id)?.attributes?.unit_of_measurement || '').toLowerCase();
  return /c\/|p\/|cent|pence/.test(unit) ? n : n * 100;
}
function psMinorUnit(hass) {
  const currency = String(hass?.config?.currency || 'AUD').toUpperCase();
  return currency === 'GBP' ? 'p' : currency === 'EUR' ? 'ct' : 'c';
}
// Major-currency daily charge, matching the integration options (e.g. AUD/day).
function psDailyUnit(hass) {
  return `${String(hass?.config?.currency || 'AUD').toUpperCase()}/day`;
}
function psMoney(hass, value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return '—';
  try {
    return new Intl.NumberFormat(hass?.locale?.language || undefined, {
      style: 'currency', currency: hass?.config?.currency || 'AUD',
    }).format(n);
  } catch (_) {
    return `$${n.toFixed(2)}`;
  }
}
function psFix(value, digits = 1) {
  const n = Number(value);
  return Number.isFinite(n) ? n.toFixed(digits) : '—';
}
function psKwText(kw) {
  if (!Number.isFinite(kw)) return '—';
  const a = Math.abs(kw);
  return a < 1 ? `${Math.round(a * 1000)} W` : `${a.toFixed(1)} kW`;
}
function psUse12h(hass) {
  const fmt = hass?.locale?.time_format;
  if (fmt === '12') return true;
  if (fmt === '24') return false;
  try {
    return new Intl.DateTimeFormat(hass?.locale?.language || undefined, { hour: 'numeric' })
      .resolvedOptions().hour12 === true;
  } catch (_) { return false; }
}
function psTime(hass, date) {
  const d = date instanceof Date ? date : new Date(date);
  if (Number.isNaN(d.getTime())) return '—';
  if (psUse12h(hass)) {
    return d.toLocaleTimeString(hass?.locale?.language || undefined, { hour: 'numeric', minute: '2-digit', hour12: true });
  }
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
}
function psDayPrefix(hass, date, now = new Date()) {
  const d = date instanceof Date ? date : new Date(date);
  const startToday = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const days = Math.floor((d - startToday) / 86_400_000);
  if (days === 0) return '';
  return d.toLocaleDateString(hass?.locale?.language || undefined, { weekday: 'short' }) + ' ';
}
function psWhen(hass, date, now = new Date()) {
  return psDayPrefix(hass, date, now) + psTime(hass, date);
}
function psDuration(minutes) {
  const m = Math.max(0, Math.round(Number(minutes) || 0));
  if (m < 60) return `${m} min`;
  const h = Math.floor(m / 60), r = m % 60;
  return r ? `${h} h ${r} min` : `${h} h`;
}
// Hours since local midnight today, so charts can share one x-axis.
function psHoursFromMidnight(date, now = new Date()) {
  const d = date instanceof Date ? date : new Date(date);
  const midnight = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  return (d - midnight) / 3_600_000;
}
function psFmtHour(hass, h, now = new Date()) {
  const midnight = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const d = new Date(midnight.getTime() + h * 3_600_000);
  return psWhen(hass, d, now);
}
function psFormatState(hass, id, attribute) {
  const s = psState(hass, id);
  if (!s) return '—';
  try {
    if (attribute) {
      if (typeof hass.formatEntityAttributeValue === 'function') {
        return hass.formatEntityAttributeValue(s, attribute);
      }
      return String(s.attributes?.[attribute] ?? '—');
    }
    if (typeof hass.formatEntityState === 'function') return hass.formatEntityState(s);
  } catch (_) { /* fall through */ }
  const unit = s.attributes?.unit_of_measurement;
  return unit ? `${s.state} ${unit}` : String(s.state);
}
function psFriendly(hass, id) {
  return psState(hass, id)?.attributes?.friendly_name || id;
}

// One in-flight request per path; results are reused for a short time so
// several cards can read the optimizer payload without hammering the API.
// Home Assistant's callApi rejects a non-2xx reply with {error, status_code,
// body}, not an Error, so the backend's refusal text lives in body.
function psApiErrorText(error) {
  const body = error?.body;
  return (body && typeof body === 'object' ? body.message || body.error : '') || error?.message || '';
}
const psApiCache = new Map();
function psApi(hass, path, ttl = PS_API_TTL_MS, force = false) {
  const now = Date.now();
  const cached = psApiCache.get(path);
  if (!force && cached && (cached.promise || now - cached.at < ttl)) {
    return cached.promise || Promise.resolve(cached.data);
  }
  if (typeof hass?.callApi !== 'function') return Promise.resolve(cached?.data ?? null);
  const entry = { at: now, data: cached?.data ?? null, promise: null };
  entry.promise = hass.callApi('GET', path)
    .then(data => { entry.data = data; entry.at = Date.now(); return data; })
    .catch(() => entry.data)
    .finally(() => { entry.promise = null; });
  psApiCache.set(path, entry);
  return entry.promise;
}
function psApiPeek(path) {
  return psApiCache.get(path)?.data ?? null;
}

// Numeric history since `start` for a set of entities: { id: [[ms, value], ...] }.
function psHistory(hass, ids, start) {
  const list = ids.filter(Boolean);
  if (!list.length) return Promise.resolve({});
  const startIso = new Date(Math.floor(start.getTime() / PS_HISTORY_TTL_MS) * PS_HISTORY_TTL_MS).toISOString();
  const path = `history/period/${startIso}?filter_entity_id=${list.join(',')}&minimal_response&no_attributes`;
  return psApi(hass, path, PS_HISTORY_TTL_MS).then(raw => {
    const out = {};
    if (!Array.isArray(raw)) return out;
    for (const series of raw) {
      if (!Array.isArray(series) || !series.length) continue;
      const id = series[0].entity_id;
      out[id] = series
        .map(row => {
          const raw = row.state ?? row.s;
          const value = raw !== null && raw !== undefined && raw !== '' ? Number(raw) : NaN;
          return [Date.parse(row.last_changed || row.lu * 1000 || row.last_updated), value];
        })
        // Keep unavailable readings as gaps, including in source attribution.
        .filter(([t]) => Number.isFinite(t));
    }
    return out;
  });
}
function psAt(series, t) {
  if (!series?.length) return NaN;
  let value = NaN;
  for (const [ts, v] of series) {
    if (ts > t) break;
    value = v;
  }
  return value;
}

function psCss(el, name) {
  return getComputedStyle(el).getPropertyValue(name).trim() || '#888';
}
function psSvg(tag, attrs, parent) {
  const e = document.createElementNS(PS_NS, tag);
  for (const k in attrs) e.setAttribute(k, attrs[k]);
  if (parent) parent.appendChild(e);
  return e;
}

// Match the plotted step or line, without inventing values outside its data.
function psChartValue(series, at) {
  const pts = (series.pts || []).filter(p => Number.isFinite(p[0]) && Number.isFinite(p[1]));
  if (!pts.length || at < pts[0][0] || at > pts[pts.length - 1][0]) return NaN;
  for (let i = 1; i < pts.length; i++) {
    if (pts[i][0] > at) {
      const [x0, y0] = pts[i - 1], [x1, y1] = pts[i];
      return series.step ? y0 : y0 + (y1 - y0) * (at - x0) / (x1 - x0);
    }
  }
  return pts[pts.length - 1][1];
}

// One interaction surface for every small chart. Property handlers replace
// themselves on resize, so redraws cannot accumulate stale model listeners.
function psChartTooltip(svg, o, sample) {
  let wrap = svg.parentElement;
  if (!wrap.classList.contains('chart-interaction')) {
    wrap = document.createElement('div');
    wrap.className = 'chart-interaction';
    svg.parentElement.insertBefore(wrap, svg);
    wrap.appendChild(svg);
  }
  let tip = wrap.querySelector('.graph-tooltip');
  if (!tip) {
    tip = document.createElement('div');
    tip.className = 'graph-tooltip';
    tip.setAttribute('role', 'status');
    wrap.appendChild(tip);
  }
  tip.hidden = true;
  const hide = () => { tip.hidden = true; svg._chartAt = null; };
  const show = at => {
    at = Math.max(o.x0, Math.min(o.x1, at));
    const rows = sample(at).filter(row => Number.isFinite(row.value));
    if (!rows.length) { hide(); return; }
    svg._chartAt = at;
    const time = o.tooltipTime ? o.tooltipTime(at) : o.xFmt ? o.xFmt(at) : at;
    tip.innerHTML = `<b>${psEsc(time)}</b>${rows.map(row => `<div><span>${psEsc(row.name)}</span><strong>${psEsc(psFix(row.value, 2))} ${psEsc(o.unit || 'kW')}</strong></div>`).join('')}`;
    tip.hidden = false;
    const w = svg.clientWidth;
    const px = 34 + (at - o.x0) / (o.x1 - o.x0) * (w - 44);
    tip.style.left = `${Math.max(0, Math.min(w - tip.offsetWidth, px - tip.offsetWidth / 2))}px`;
  };
  svg.setAttribute('tabindex', '0');
  const move = e => {
    const r = svg.getBoundingClientRect();
    const px = (e.clientX - r.left) * svg.clientWidth / r.width;
    if (px < 34 || px > svg.clientWidth - 10) { hide(); return; }
    show(o.x0 + (px - 34) / (svg.clientWidth - 44) * (o.x1 - o.x0));
  };
  svg.onpointermove = move;
  svg.onpointerdown = move;
  svg.onpointerleave = hide;
  svg.onpointercancel = hide;
  svg.onblur = hide;
  svg.onkeydown = e => {
    if (e.key === 'Escape') { hide(); return; }
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
    e.preventDefault();
    show((svg._chartAt ?? o.x0) + (e.key === 'ArrowRight' ? 1 : -1) * (o.tooltipStep || (o.x1 - o.x0) / 96));
  };
}

// Line/step chart in the design's style. Series points are [x, y].
function psChart(svg, o) {
  const W = svg.clientWidth, H = svg.clientHeight;
  if (!W) return;
  svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
  svg.textContent = '';
  const css = name => psCss(svg, name);
  const L = 34, R = 10, T = 10, B = 20;
  const x = v => L + (v - o.x0) / (o.x1 - o.x0) * (W - L - R);
  const y = v => T + (1 - (v - o.y0) / (o.y1 - o.y0)) * (H - T - B);
  (o.yTicks || []).forEach(v => {
    psSvg('line', { x1: L, x2: W - R, y1: y(v), y2: y(v), stroke: v === 0 ? css('--border-hi') : css('--grid-line') }, svg);
    psSvg('text', { x: L - 5, y: y(v) + 3.5, 'text-anchor': 'end' }, svg).textContent = o.yFmt ? o.yFmt(v) : v;
  });
  const span = o.x1 - o.x0, step = span > 30 ? 12 : span > 14 ? 6 : 3;
  for (let h = Math.ceil(o.x0 / step) * step; h <= o.x1; h += step) {
    const px = x(h);
    if (px < L + 14 || px > W - R - 14) continue;
    psSvg('text', { x: px, y: H - 4, 'text-anchor': 'middle' }, svg).textContent = o.xFmt ? o.xFmt(h) : h;
  }
  o.series.forEach(s => {
    const pts = (s.pts || []).filter(p => Number.isFinite(p[0]) && Number.isFinite(p[1]));
    if (!pts.length) return;
    let d = '';
    pts.forEach((p, i) => {
      if (s.step && i) d += `L${x(p[0])},${y(pts[i - 1][1])} `;
      d += `${i ? 'L' : 'M'}${x(p[0])},${y(p[1])} `;
    });
    if (s.fill) {
      const base = y(Math.max(o.y0, 0));
      psSvg('path', { d: d + `L${x(pts[pts.length - 1][0])},${base} L${x(pts[0][0])},${base} Z`, fill: css(s.fill), opacity: s.fillOp || 0.18 }, svg);
    }
    psSvg('path', {
      d, fill: 'none', stroke: css(s.c), 'stroke-width': s.w || 1.75,
      'stroke-dasharray': s.dash || 'none', 'stroke-linejoin': 'round', 'stroke-linecap': 'round',
    }, svg);
  });
  (o.marks || []).forEach(m => {
    if (!Number.isFinite(m.x) || !Number.isFinite(m.y) || m.x < o.x0 || m.x > o.x1) return;
    const dot = psSvg('circle', {
      cx: x(m.x), cy: y(Math.min(o.y1, Math.max(o.y0, m.y))), r: 4,
      fill: m.hollow ? css('--card') : css(m.c), stroke: css(m.c), 'stroke-width': 2,
    }, svg);
    if (m.title) psSvg('title', {}, dot).textContent = m.title;
  });
  if (o.now != null) {
    psSvg('line', { x1: x(o.now), x2: x(o.now), y1: T, y2: H - B, stroke: css('--fg'), 'stroke-width': 1, opacity: 0.7 }, svg);
  }
  psChartTooltip(svg, o, at => o.series.map(s => {
    const value = psChartValue(s, at);
    return { name: s.name, value: s.abs ? Math.abs(value) : value };
  }));
}

// Bar chart with positive and negative colours.
function psBars(svg, o) {
  const W = svg.clientWidth, H = svg.clientHeight;
  if (!W) return;
  svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
  svg.textContent = '';
  const css = name => psCss(svg, name);
  const L = 34, R = 10, T = 10, B = 20, n = o.vals.length || 1;
  const y = v => T + (1 - (v - o.y0) / (o.y1 - o.y0)) * (H - T - B);
  const bw = (W - L - R) / n;
  (o.yTicks || []).forEach(v => {
    psSvg('line', { x1: L, x2: W - R, y1: y(v), y2: y(v), stroke: v === 0 ? css('--border-hi') : css('--grid-line') }, svg);
    psSvg('text', { x: L - 5, y: y(v) + 3.5, 'text-anchor': 'end' }, svg).textContent = o.yFmt ? o.yFmt(v) : v;
  });
  // Optional `down`: a second, positive series drawn below the line in the
  // negative colour (export under import), each bar a single period.
  const gap = o.down ? Math.min(6, bw * 0.2) : (bw > 3 ? 0.6 : 0);
  const rect = (v, i, colour) => psSvg('rect', {
    x: L + i * bw + (o.down ? gap / 2 : 0), y: Math.min(y(v), y(0)), width: Math.max(0.5, bw - gap),
    height: Math.abs(y(v) - y(0)), fill: css(colour),
  }, svg);
  o.vals.forEach((v, i) => {
    if (!Number.isFinite(v) || v === 0) return;
    rect(v, i, v >= 0 ? o.pos : o.neg);
  });
  (o.down || []).forEach((v, i) => {
    if (!Number.isFinite(v) || v <= 0) return;
    rect(-v, i, o.neg);
  });
  let labelRight = -Infinity;
  (o.labels || []).forEach(([i, txt, anchor = 'middle']) => {
    const label = psSvg('text', { x: L + i * bw, y: H - 4, 'text-anchor': anchor }, svg);
    label.textContent = txt;
    // A midnight tick can sit only one bar after the start time. Measure the
    // localized text on every draw so narrow cards and 12-hour times still fit.
    const width = label.getComputedTextLength?.() || String(txt).length * 7;
    const offset = anchor === 'start' ? 0 : anchor === 'end' ? width : width / 2;
    const left = Math.max(L, Math.min(W - R - width, L + i * bw - offset));
    if (width > W - L - R || left < labelRight + 8) {
      label.remove();
      return;
    }
    label.setAttribute('x', left);
    label.setAttribute('text-anchor', 'start');
    labelRight = left + width;
  });
  const names = o.names || ['Charging', 'Discharging'];
  psChartTooltip(svg, { x0: 0, x1: n, unit: o.unit, tooltipStep: 1, tooltipTime: at => o.times?.[Math.min(n - 1, Math.floor(at))] || '' }, at => {
    const i = Math.min(n - 1, Math.floor(at)), value = o.vals[i];
    if (o.down) return [{ name: names[0], value }, ...(names[1] ? [{ name: names[1], value: o.down[i] }] : [])];
    return [{ name: value >= 0 ? names[0] : names[1], value: Math.abs(value) }];
  });
}

function psNiceMax(values, floor = 1) {
  const max = Math.max(floor, ...values.filter(Number.isFinite));
  const steps = [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10];
  const mag = 10 ** Math.floor(Math.log10(max));
  for (const s of steps) if (s * mag >= max) return s * mag;
  return 10 * mag;
}
function psTicks(min, max, count = 3) {
  const span = max - min;
  if (span <= 0) return [min];
  const raw = span / count, mag = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map(s => s * mag).find(s => s >= raw) || raw;
  const out = [];
  for (let v = Math.ceil(min / step) * step; v <= max + 1e-9; v += step) out.push(Math.round(v * 100) / 100);
  return out;
}

// Normalise an optimizer schedule into one row per interval.
function psSchedule(data) {
  const s = data?.schedule || {};
  const ts = Array.isArray(s.timestamps) ? s.timestamps : [];
  const arr = key => (Array.isArray(s[key]) ? s[key] : []);
  const soc = arr('soc'), charge = arr('charge_w'), discharge = arr('discharge_w');
  const consume = arr('battery_consume_w'), exportW = arr('battery_export_w'), ev = arr('ev_charging_w');
  const imp = arr('import_price'), exp = arr('export_price'), gridImport = arr('grid_import_w');
  const exportValue = arr('export_value_price');
  // Planned command per slot. Older backends omit it; fall back to power.
  const actions = arr('action');
  const hasActions = actions.length === ts.length;
  const numeric = v => v !== null && v !== undefined && v !== '' && Number.isFinite(Number(v)) ? Number(v) : NaN;
  const detailed = consume.length === ts.length && exportW.length === ts.length;
  const rows = [];
  for (let i = 0; i < ts.length; i++) {
    const t = Date.parse(ts[i]);
    if (!Number.isFinite(t)) continue;
    const c = Math.max(0, Number(charge[i]) || 0);
    const d = Math.max(0, Number(discharge[i]) || 0);
    const ex = detailed ? Math.max(0, Number(exportW[i]) || 0) : 0;
    const co = detailed ? Math.max(0, Number(consume[i]) || 0) : d;
    // Site import bounds the grid-backed part of battery charging. Missing
    // source data must keep the generic label rather than imply free solar.
    const gi = numeric(gridImport[i]);
    const gridChargeKw = Number.isFinite(gi) ? Math.min(c, Math.max(0, gi)) / 1000 : NaN;
    const chargeAct = gridChargeKw <= 1e-9 ? 'solar' : 'charge';
    let act = 'hold';
    if (hasActions && actions[i]) {
      // Label by the command, not by battery power: a full battery under
      // self-consumption moves ~0 W but is not an idle hold.
      act = /discharge/i.test(actions[i]) ? 'export' : psActionKey(actions[i]);
      if (act === 'charge') act = c > 50 ? chargeAct : 'charge';
      else if (act === 'self' && c > 50) act = 'solar';
    } else if (c > 50) act = chargeAct;
    else if (ex > 50) act = 'export';
    else if (co > 50 || d > 50) act = 'self';
    rows.push({
      t, act,
      soc: psPercent(soc[i]),
      chargeKw: c / 1000, dischargeKw: d / 1000, exportKw: ex / 1000,
      evKw: Math.max(0, Number(ev[i]) || 0) / 1000,
      gridImportKw: Number.isFinite(gi) ? Math.max(0, gi) / 1000 : NaN,
      gridChargeKw,
      imp: Number.isFinite(Number(imp[i])) && imp[i] !== null ? Number(imp[i]) * 100 : NaN,
      exp: Number.isFinite(Number(exp[i])) && exp[i] !== null ? Number(exp[i]) * 100 : NaN,
      exportValuePrice: (Number.isFinite(numeric(exportValue[i])) ? numeric(exportValue[i]) : numeric(exp[i])) * 100,
    });
  }
  const interval = rows.length > 1 ? Math.max(1, Math.round((rows[1].t - rows[0].t) / 60_000)) : 30;
  return { rows, interval };
}
const PS_ACT = {
  charge: ['Charge', '--green'],
  solar: ['Solar charge', '--yellow'],
  self: ['Power the home', '--purple'],
  hold: ['Hold', '--hold'],
  export: ['Export', '--red'],
};
function psActionKey(action) {
  const a = String(action || '').toLowerCase();
  // The API reports an active discharge command as "discharge": that is the
  // battery export the plan rows show. "no_discharge" (EV preserve) is not.
  if (a === 'discharge') return 'export';
  if (a.includes('charge') && !a.includes('discharge')) return 'charge';
  if (a.includes('export')) return 'export';
  if (a === 'idle' || a.includes('hold')) return 'hold';
  if (a.includes('self') || a.includes('consum') || a.includes('discharge') || a.includes('home')) return 'self';
  return a ? 'self' : '';
}
// When the plan stops doing `act`, following the run that contains `now`.
// The optimizer's current_action_end_time is only the end of its current
// step (often 5 minutes away), which read as "the battery runs out then".
function psPlannedRunEnd(rows, interval, act, now) {
  const step = interval * 60_000;
  const i = rows.findIndex(r => r.t <= now && now < r.t + step);
  if (i < 0 || !act || rows[i].act !== act) return null;
  let j = i;
  while (j + 1 < rows.length && rows[j + 1].act === act && rows[j + 1].t - rows[j].t <= step) j += 1;
  return rows[j].t + step;
}

// The next planned change of action. next_action is often the current action
// again (the optimizer re-checking), so prefer the first run in next_actions
// that actually differs.
function psNextChange(data, actKey, now) {
  const runs = Array.isArray(data?.next_actions) ? data.next_actions : [];
  for (const run of runs) {
    const key = psActionKey(run?.action);
    const t = Date.parse(run?.timestamp);
    if (key && key !== actKey && Number.isFinite(t) && t > now - 60_000) return { key, t };
  }
  const key = psActionKey(data?.next_action);
  const t = Date.parse(data?.next_action_time);
  return key && key !== actKey && Number.isFinite(t) ? { key, t } : null;
}

// Contiguous runs of one action; a different action always starts a new run.
function psWindows(rows, interval, act, fromT) {
  const out = [];
  let cur = null;
  for (const r of rows) {
    if (r.t + interval * 60_000 <= fromT) continue;
    if (r.act === act) {
      if (cur && r.t - cur.end <= interval * 60_000) {
        cur.end = r.t + interval * 60_000; cur.rows.push(r);
      } else {
        cur = { start: Math.max(r.t, fromT), end: r.t + interval * 60_000, rows: [r] };
        out.push(cur);
      }
    } else cur = null;
  }
  return out;
}

// ─── Native card base ────────────────────────────────────────────
// Light-DOM element: the board's shadow stylesheet styles it. Subclasses
// implement _signature() (cheap change detection) and _render().

class PsCardBase extends HTMLElement {
  constructor() {
    super();
    this._config = {};
    this._hass = null;
    this._renderQueued = false;
    this._lastSig = null;
    this._resizeObserver = null;
  }

  set config(config) { this._config = config || {}; this._lastSig = null; this._queue(); }
  get config() { return this._config; }
  set hass(hass) { this._hass = hass; this._queue(); }
  get hass() { return this._hass; }

  get ents() { return this._config.entities || {}; }

  connectedCallback() {
    this.dataset.native = '';
    if (this._wantsResize && !this._resizeObserver && 'ResizeObserver' in window) {
      let lastWidth = 0;
      this._resizeObserver = new ResizeObserver(entries => {
        const w = Math.round(entries[0]?.contentRect?.width || 0);
        if (w && w !== lastWidth) { lastWidth = w; this._draw(); }
      });
      this._resizeObserver.observe(this);
    }
    this._queue();
  }

  disconnectedCallback() {
    if (this._resizeObserver) { this._resizeObserver.disconnect(); this._resizeObserver = null; }
  }

  _queue() {
    if (this._renderQueued || !this._hass) return;
    this._renderQueued = true;
    // A microtask, not requestAnimationFrame: rAF pauses in background tabs
    // and some kiosk browsers, which left cards empty until the next state.
    queueMicrotask(() => {
      this._renderQueued = false;
      if (!this.isConnected || !this._hass) return;
      const sig = this._signature();
      if (sig === this._lastSig) return;
      this._lastSig = sig;
      this._render();
      this._draw();
    });
  }

  // Re-render on the next frame even if entity states did not change (for
  // example when an API payload arrives).
  _invalidate() { this._lastSig = null; this._queue(); }

  _signature() {
    const ids = Object.values(this.ents).flat().filter(Boolean);
    return ids.map(id => {
      const s = this._hass?.states?.[id];
      return s ? `${s.state}|${s.last_updated}` : '-';
    }).join(';');
  }

  _render() {}
  _draw() {}

  _call(domain, service, data = {}) {
    return this._hass.callService(domain, service, data)
      .then(() => true)
      .catch(err => { this._toast(`Could not complete that: ${err?.message || err}`); return false; });
  }

  _toast(message) {
    this.dispatchEvent(new CustomEvent('ps-toast', { detail: message, bubbles: true, composed: true }));
  }

  _signal(name, detail) {
    this.dispatchEvent(new CustomEvent(name, { detail, bubbles: true, composed: true }));
  }

  // The metric whose detail (as opened from Right now) this card can show.
  _detailMetric(metric) {
    return psMetricEntity(this._config.detail || {}, metric) ? metric : null;
  }

  _onDetailClick(e) {
    const el = e.target?.closest?.('[data-detail]');
    if (!el) return;
    // A tap on a row's value returns focus to the row's button.
    const opener = el.previousElementSibling?.querySelector?.('button[data-detail]') || el;
    this._signal('ps-detail-open', { metric: el.dataset.detail, entities: this._config.detail || {}, opener });
  }

  // Cached data now; re-render once when a request in flight lands. A
  // resolved cache hit must not invalidate, or render -> _api -> render loops.
  _api(path, ttl, force) {
    const p = psApi(this._hass, path, ttl, force);
    if (psApiCache.get(path)?.promise === p) p.then(() => this._invalidate());
    return psApiPeek(path);
  }
}

// ─── Board ───────────────────────────────────────────────────────

class PowerSyncBoard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: 'open' });
    this._config = { cards: [] };
    this._hass = null;
    this._built = false;
    this._els = {};
    this._bodies = {};
    this._customizing = false;
    this._showingHidden = false;
    this._hidden = new Set(psStore(PS_HIDDEN_KEY, []));
    this._lanes = 0;
    this._model = null;
    this._drag = null;
    this._toastTimer = null;
    this._resizeTimer = null;
    this._helpersPromise = null;
  }

  setConfig(config) {
    this._config = { cards: [], ...config };
    if (this._built) this._buildCards();
  }

  getCardSize() { return 20; }

  set hass(hass) {
    this._hass = hass;
    const dark = hass?.themes?.darkMode !== false;
    this.setAttribute('data-theme', dark ? 'dark' : 'light');
    if (!this._built) this._build();
    for (const body of Object.values(this._bodies)) {
      if (body) body.hass = hass;
    }
    if (this._detail?.isConnected) this._detail.hass = hass;
    this._updateLive();
  }

  connectedCallback() {
    PowerSyncBoard._loadFonts();
    if (this._built && !this._ro) this._observe();
  }

  disconnectedCallback() {
    if (this._ro) { this._ro.disconnect(); this._ro = null; }
  }

  static _loadFonts() {
    if (document.getElementById('power-sync-board-fonts')) return;
    const link = document.createElement('link');
    link.id = 'power-sync-board-fonts';
    link.rel = 'stylesheet';
    link.href = 'https://fonts.googleapis.com/css2?family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700&family=JetBrains+Mono:wght@400;500;600&display=swap';
    document.head.appendChild(link);
  }

  get _cards() {
    return (this._config.cards || []).filter(c => c && c.key);
  }

  _title(key) {
    return this._cards.find(c => c.key === key)?.title || key;
  }

  _build() {
    this._built = true;
    const root = this.shadowRoot;
    root.innerHTML = `
      <style>${PS_CSS}</style>
      <div class="wrap">
        <header class="top">
          <div class="brand"><b>PowerSync</b></div>
          <div class="live" id="live"><i aria-hidden="true"></i><span id="live-t">Live</span></div>
          <div class="tools">
            <button type="button" class="tbtn" id="t-hidden" hidden aria-pressed="false">Show hidden (0)</button>
            <button type="button" class="tbtn" id="t-reset">Reset layout</button>
            <button type="button" class="tbtn" id="t-cust" aria-pressed="false">Customize layout</button>
          </div>
        </header>
        <div class="custom-hint" id="cust-hint" hidden>Drag a card by its handle, or use the arrows, to move it. Hide removes a card from the dashboard. Show hidden brings hidden cards back so you can unhide them. Your layout is saved in this browser, separately for 1, 2 and 3 columns.</div>
        <main class="board" id="board">
          <div class="zone-wide" id="zone-wide"></div>
          <div class="lanes" id="lanes"></div>
        </main>
      </div>
      <div class="toast" id="toast" role="status" aria-live="polite"></div>`;
    this._$ = sel => root.querySelector(sel);
    this._$$ = (sel, r = root) => Array.from(r.querySelectorAll(sel));
    this._bindTools();
    this._buildCards();
    this._observe();
    root.addEventListener('ps-toast', e => this._toast(e.detail));
    root.addEventListener('ps-settings-open', e => {
      const { row, opener } = e.detail || {};
      if (PS_SETTING_EDITORS[row?.editor] && opener) psOpenSettings(root, this._hass, row, opener);
    });
    root.addEventListener('ps-settings-saved', e => {
      if (e.detail === 'power_sync/ev/solar_surplus_config') this._bodies.ev?.refresh?.();
    });
    root.addEventListener('ps-detail-open', e => {
      const cards = this._cards.map(c => c.key).filter(k => this._isShown(k));
      this._detail = psOpenDetail(root, this._hass, e.detail, cards) || this._detail;
    });
    root.addEventListener('ps-goto', e => this._goto(e.detail?.key));
  }

  // Bring a card into view from a Right now tile or a detail link.
  _goto(key) {
    const el = this._els[key];
    if (!el) { this._toast('That card isn’t on this dashboard'); return; }
    if (!this._isShown(key) || !el.isConnected) {
      this._toast(`${this._title(key)} is hidden. Use Customize layout, then Show hidden, to bring it back.`);
      return;
    }
    el.scrollIntoView?.({ behavior: 'smooth', block: 'start' });
    if (!el.hasAttribute('tabindex')) el.setAttribute('tabindex', '-1');
    el.focus?.({ preventScroll: true });
  }

  _observe() {
    if (!('ResizeObserver' in window)) return;
    this._ro = new ResizeObserver(() => {
      clearTimeout(this._resizeTimer);
      this._resizeTimer = setTimeout(() => {
        if (this._drag) return;
        if (this._laneCount() !== this._lanes) this._render();
      }, 80);
    });
    this._ro.observe(this._$('#board'));
  }

  _toast(message) {
    const el = this._$('#toast');
    if (!el) return;
    el.textContent = message;
    el.classList.add('show');
    clearTimeout(this._toastTimer);
    this._toastTimer = setTimeout(() => el.classList.remove('show'), 2600);
  }

  _updateLive() {
    const el = this._$?.('#live-t');
    if (!el || !this._hass) return;
    const connected = this._hass.connected !== false;
    this._$('#live').classList.toggle('stale', !connected);
    el.textContent = connected ? `Live, updated ${psTime(this._hass, new Date())}` : 'Reconnecting to Home Assistant';
  }

  _helpers() {
    if (!this._helpersPromise) {
      this._helpersPromise = typeof window.loadCardHelpers === 'function'
        ? window.loadCardHelpers().catch(() => null)
        : Promise.resolve(null);
    }
    return this._helpersPromise;
  }

  _buildCards() {
    this._els = {};
    this._bodies = {};
    for (const c of this._cards) {
      const a = document.createElement('article');
      a.className = 'card';
      a.dataset.key = c.key;
      a.dataset.size = c.size === 'wide' ? 'wide' : 'std';
      a.setAttribute('aria-labelledby', `h-${c.key}`);
      if (c.ownHeader) a.classList.add('own-header');
      const header = c.ownHeader
        ? `<h2 id="h-${psEsc(c.key)}" hidden>${psEsc(c.title)}</h2>`
        : `<header class="card-h"><h2 id="h-${psEsc(c.key)}">${psEsc(c.title)}</h2>${c.meta ? `<span class="meta">${psEsc(c.meta)}</span>` : ''}${c.refresh ? `<span class="act"><button type="button" class="icon-btn" data-refresh aria-label="Refresh ${psEsc(c.title)}">${PS_ICON.refresh}</button></span>` : ''}</header>`;
      a.innerHTML = `
        <div class="cust-bar">
          <button type="button" class="grip" aria-label="Drag to move ${psEsc(c.title)}">${PS_ICON.grip}<span>Move</span></button>
          ${c.ownHeader ? `<span class="ttl">${psEsc(c.title)}</span>` : ''}
          <span class="sp"></span>
          <button type="button" class="mv" data-mv="left" aria-label="Move ${psEsc(c.title)} to the previous column">←</button>
          <button type="button" class="mv" data-mv="up" aria-label="Move ${psEsc(c.title)} up">↑</button>
          <button type="button" class="mv" data-mv="down" aria-label="Move ${psEsc(c.title)} down">↓</button>
          <button type="button" class="mv" data-mv="right" aria-label="Move ${psEsc(c.title)} to the next column">→</button>
          <button type="button" class="hide">Hide</button>
        </div>
        ${header}
        <div class="card-b"></div>`;
      const body = a.querySelector('.card-b');
      if (c.native) {
        const el = document.createElement(c.native);
        el.config = c.config || {};
        if (this._hass) el.hass = this._hass;
        body.appendChild(el);
        this._bodies[c.key] = el;
      } else if (c.card) {
        body.classList.add('legacy');
        this._bodies[c.key] = null;
        this._mountLegacy(c, body);
      }
      const refresh = a.querySelector('[data-refresh]');
      if (refresh) {
        refresh.addEventListener('click', () => {
          const el = this._bodies[c.key];
          if (el && typeof el.refresh === 'function') el.refresh();
        });
      }
      this._els[c.key] = a;
    }
    this._render();
  }

  async _mountLegacy(c, body) {
    const helpers = await this._helpers();
    let el;
    try {
      if (helpers) {
        el = helpers.createCardElement(c.card);
      } else {
        const tag = String(c.card.type || '').startsWith('custom:')
          ? c.card.type.slice(7)
          : `hui-${c.card.type}-card`;
        el = document.createElement(tag);
        el.setConfig?.(c.card);
      }
    } catch (err) {
      body.innerHTML = `<p class="empty">This card could not load: ${psEsc(err?.message || err)}</p>`;
      return;
    }
    if (this._hass) el.hass = this._hass;
    body.appendChild(el);
    this._bodies[c.key] = el;
  }

  _bindTools() {
    const $ = this._$;
    $('#t-cust').addEventListener('click', () => {
      this._customizing = !this._customizing;
      if (!this._customizing && this._showingHidden) { this._showingHidden = false; this._render(); }
      else this._sync();
    });
    $('#t-hidden').addEventListener('click', () => {
      this._showingHidden = !this._showingHidden;
      if (this._showingHidden) this._customizing = true;
      this._render();
    });
    $('#t-reset').addEventListener('click', () => {
      psStoreDel(PS_LAYOUT_KEY);
      psStoreDel(PS_HIDDEN_KEY);
      this._hidden = new Set();
      this._showingHidden = false;
      this._render();
      this._toast('Layout reset');
    });

    const board = $('#board');
    board.addEventListener('click', e => this._onBoardClick(e));
    board.addEventListener('pointerdown', e => this._onPointerDown(e));
    board.addEventListener('pointermove', e => this._onPointerMove(e));
    board.addEventListener('pointerup', () => this._endDrag());
    board.addEventListener('pointercancel', () => this._endDrag());
  }

  _laneCount() {
    const w = this._$('#board')?.clientWidth || this.clientWidth || window.innerWidth;
    return w < 760 ? 1 : w < 1180 ? 2 : 3;
  }

  _isShown(key) {
    return !!this._els[key] && (!this._hidden.has(key) || this._showingHidden);
  }

  _layoutFor(n) {
    const keys = this._cards.map(c => c.key);
    const present = new Set(keys);
    const wideKeys = this._cards.filter(c => c.size === 'wide').map(c => c.key);
    const saved = (psStore(PS_LAYOUT_KEY, {}) || {})[n];
    const defaults = PS_DEFAULT_LAYOUT[n] || PS_DEFAULT_LAYOUT[3];
    let wide = saved && Array.isArray(saved.wide) ? saved.wide.slice() : PS_DEFAULT_LAYOUT.wide.slice();
    let lanes = saved && Array.isArray(saved.lanes) && saved.lanes.length === n
      ? saved.lanes.map(l => (Array.isArray(l) ? l.slice() : []))
      : defaults.map(l => l.slice());
    wide = wide.filter(k => wideKeys.includes(k));
    wideKeys.forEach(k => { if (!wide.includes(k)) wide.push(k); });
    // Keep unknown keys in the saved model (a card may come back), but place
    // every present standard card exactly once.
    const seen = new Set();
    lanes = lanes.map(l => l.filter(k => {
      if (wideKeys.includes(k) || seen.has(k)) return false;
      seen.add(k);
      return true;
    }));
    for (const k of keys) {
      if (wideKeys.includes(k) || seen.has(k)) continue;
      const defaultLane = defaults.findIndex(l => l.includes(k));
      const target = defaultLane >= 0 && lanes[defaultLane]
        ? lanes[defaultLane]
        : lanes.reduce((a, b) => (a.filter(x => present.has(x)).length <= b.filter(x => present.has(x)).length ? a : b));
      target.push(k);
      seen.add(k);
    }
    return { wide, lanes };
  }

  _render() {
    if (!this._built) return;
    const n = this._laneCount();
    this._lanes = n;
    this._model = this._layoutFor(n);
    const zoneWide = this._$('#zone-wide'), lanesEl = this._$('#lanes');
    lanesEl.style.setProperty('--lanes', n);
    for (const el of Object.values(this._els)) el.remove();
    this._model.wide.forEach(k => { if (this._isShown(k)) zoneWide.appendChild(this._els[k]); });
    lanesEl.textContent = '';
    this._model.lanes.forEach((keys, i) => {
      const lane = document.createElement('div');
      lane.className = 'lane';
      lane.dataset.lane = i;
      keys.forEach(k => { if (this._isShown(k)) lane.appendChild(this._els[k]); });
      lanesEl.appendChild(lane);
    });
    this._sync();
  }

  _mergeOrder(base, dom) {
    const out = dom.slice(), domSet = new Set(dom);
    base.forEach((k, i) => {
      if (domSet.has(k)) return;
      const prev = base.slice(0, i).reverse().find(p => out.includes(p));
      out.splice(prev ? out.indexOf(prev) + 1 : 0, 0, k);
    });
    return out;
  }

  _saveLayout() {
    const $$ = this._$$;
    const domWide = $$('.card', this._$('#zone-wide')).map(e => e.dataset.key);
    const domLanes = $$('.lane', this._$('#lanes')).map(l => $$('.card', l).map(e => e.dataset.key));
    const onScreen = new Set(domLanes.flat());
    this._model.wide = this._mergeOrder(this._model.wide, domWide);
    this._model.lanes = this._model.lanes.map((base, i) => this._mergeOrder(
      base.filter(k => !onScreen.has(k) || domLanes[i].includes(k)),
      domLanes[i],
    ));
    const all = psStore(PS_LAYOUT_KEY, {}) || {};
    all[this._lanes] = this._model;
    psStoreSet(PS_LAYOUT_KEY, all);
  }

  _sync() {
    const $ = this._$, $$ = this._$$;
    $('#board').classList.toggle('customizing', this._customizing);
    $('#cust-hint').hidden = !this._customizing;
    const tc = $('#t-cust');
    tc.textContent = this._customizing ? 'Done' : 'Customize layout';
    tc.setAttribute('aria-pressed', String(this._customizing));
    const hiddenPresent = [...this._hidden].filter(k => this._els[k]);
    if (!hiddenPresent.length) this._showingHidden = false;
    const th = $('#t-hidden');
    th.hidden = hiddenPresent.length === 0;
    th.textContent = `${this._showingHidden ? 'Hide hidden' : 'Show hidden'} (${hiddenPresent.length})`;
    th.setAttribute('aria-pressed', String(this._showingHidden));
    const visibleCount = Object.keys(this._els).filter(k => !this._hidden.has(k)).length;
    for (const el of Object.values(this._els)) {
      const k = el.dataset.key, isH = this._hidden.has(k);
      el.classList.toggle('is-hidden', isH);
      const hb = el.querySelector('.hide');
      hb.textContent = isH ? 'Unhide' : 'Hide';
      hb.disabled = !isH && visibleCount <= 1;
      hb.setAttribute('aria-label', `${isH ? 'Unhide' : 'Hide'} ${this._title(k)}`);
      const parent = el.parentElement;
      if (!parent) continue;
      const sibs = $$('.card', parent), i = sibs.indexOf(el);
      el.querySelector('[data-mv="up"]').disabled = i <= 0;
      el.querySelector('[data-mv="down"]').disabled = i >= sibs.length - 1;
      const wide = el.dataset.size === 'wide', li = Number(parent.dataset.lane || 0);
      const left = el.querySelector('[data-mv="left"]'), right = el.querySelector('[data-mv="right"]');
      left.hidden = wide || this._lanes < 2;
      right.hidden = wide || this._lanes < 2;
      left.disabled = li <= 0;
      right.disabled = li >= this._lanes - 1;
    }
  }

  _onBoardClick(e) {
    if (!this._customizing) return;
    const path = e.composedPath();
    const card = path.find(n => n.classList?.contains('card'));
    if (!card) return;
    const k = card.dataset.key;
    const hideBtn = path.find(n => n.classList?.contains('hide'));
    if (hideBtn) {
      if (this._hidden.has(k)) { this._hidden.delete(k); this._toast(`${this._title(k)} is back on the dashboard`); }
      else { this._hidden.add(k); this._toast(`${this._title(k)} hidden`); }
      psStoreSet(PS_HIDDEN_KEY, [...this._hidden]);
      if (this._hidden.has(k) && !this._showingHidden) card.remove();
      this._sync();
      return;
    }
    const mv = path.find(n => n.dataset?.mv);
    if (!mv) return;
    const parent = card.parentElement, dir = mv.dataset.mv;
    if (dir === 'up' && card.previousElementSibling) parent.insertBefore(card, card.previousElementSibling);
    if (dir === 'down' && card.nextElementSibling) parent.insertBefore(card.nextElementSibling, card);
    if (dir === 'left' || dir === 'right') {
      const lanes = this._$$('.lane', this._$('#lanes'));
      const li = Number(parent.dataset.lane) + (dir === 'left' ? -1 : 1);
      if (lanes[li]) {
        const idx = this._$$('.card', parent).indexOf(card);
        lanes[li].insertBefore(card, this._$$('.card', lanes[li])[idx] || null);
      }
    }
    this._saveLayout();
    this._sync();
    mv.focus();
  }

  _onPointerDown(e) {
    if (!this._customizing) return;
    const path = e.composedPath();
    const grip = path.find(n => n.classList?.contains('grip'));
    if (!grip) return;
    const card = path.find(n => n.classList?.contains('card'));
    const r = card.getBoundingClientRect();
    e.preventDefault();
    try { grip.setPointerCapture(e.pointerId); } catch (_) { /* older browsers */ }
    const ph = document.createElement('div');
    ph.className = 'placeholder';
    ph.style.height = `${r.height}px`;
    card.parentElement.insertBefore(ph, card);
    card.classList.add('dragging');
    card.style.width = `${r.width}px`;
    card.style.left = `${r.left}px`;
    card.style.top = `${r.top}px`;
    this._drag = { card, ph, dx: e.clientX - r.left, dy: e.clientY - r.top, wide: card.dataset.size === 'wide' };
  }

  _onPointerMove(e) {
    const drag = this._drag;
    if (!drag) return;
    drag.card.style.left = `${e.clientX - drag.dx}px`;
    drag.card.style.top = `${e.clientY - drag.dy}px`;
    let container = this._$('#zone-wide');
    if (!drag.wide) {
      const lanes = this._$$('.lane', this._$('#lanes'));
      container = lanes.reduce((best, l) => {
        const r = l.getBoundingClientRect();
        const d = e.clientX < r.left ? r.left - e.clientX : e.clientX > r.right ? e.clientX - r.right : 0;
        return d < best.d ? { l, d } : best;
      }, { l: lanes[0], d: Infinity }).l;
    }
    const after = this._$$('.card', container)
      .filter(c => c !== drag.card)
      .find(c => { const r = c.getBoundingClientRect(); return e.clientY < r.top + r.height / 2; });
    container.insertBefore(drag.ph, after || null);
    if (e.clientY < 60) window.scrollBy(0, -14);
    else if (e.clientY > window.innerHeight - 60) window.scrollBy(0, 14);
  }

  _endDrag() {
    const drag = this._drag;
    if (!drag) return;
    drag.ph.parentElement.insertBefore(drag.card, drag.ph);
    drag.ph.remove();
    drag.card.classList.remove('dragging');
    drag.card.removeAttribute('style');
    this._drag = null;
    this._saveLayout();
    this._sync();
  }
}

// ─── Generic native cards ────────────────────────────────────────

// Rows of label and formatted state. Config: { rows: [{ entity, name,
// attribute?, ok?: [states], warn?: [states], text?: bool }], note? }.
class PsKvCard extends PsCardBase {
  _signature() {
    return (this._config.rows || []).map(r => {
      const s = this._hass?.states?.[r.entity];
      return s ? `${s.state}|${s.last_updated}` : '-';
    }).join(';');
  }

  _render() {
    const hass = this._hass;
    const rows = (this._config.rows || []).filter(r => psState(hass, r.entity));
    if (!rows.length) {
      this.innerHTML = '<p class="empty">Waiting for data.</p>';
      return;
    }
    const html = rows.map(r => {
      const s = psState(hass, r.entity);
      const raw = r.attribute ? s.attributes?.[r.attribute] : s.state;
      const text = psFormatState(hass, r.entity, r.attribute);
      const numeric = Number.isFinite(Number(raw));
      const cls = [
        !numeric || r.text ? 'txt' : '',
        (r.ok || []).includes(String(raw)) ? 'ok' : '',
        (r.warn || []).includes(String(raw)) ? 'warn' : '',
      ].filter(Boolean).join(' ');
      return `<dt>${psEsc(r.name || psFriendly(hass, r.entity))}</dt><dd class="${cls}">${psEsc(text)}</dd>`;
    }).join('');
    this.innerHTML = `<dl class="kv">${html}</dl>${this._config.note ? `<p class="hint">${psEsc(this._config.note)}</p>` : ''}`;
  }
}

// Editors use the existing partial-update APIs. Only changed fields are sent;
// toggles on the card remain independent of an open settings draft.
const PS_SETTING_FIELDS = {
  auto_update_time: { label: 'Scheduled update time', type: 'time', help: 'Home Assistant local time. PowerSync may restart Home Assistant after installing an update.' },
  backup_reserve: { label: 'Manual export floor', unit: '%', min: 0, max: 100, ratio: true, help: 'Used when the recommended reserve is not applied.' },
  daily_supply_charge: { label: 'Daily supply charge', dailyUnit: true, min: 0, step: 'any', help: 'Daily fixed charge in your tariff currency, not cents. For example, enter 1.67 for 166.67 c/day.' },
  cost_neutral_daily_target: { label: 'Cost Neutral daily target (optional)', dailyUnit: true, min: 0, max: 20, step: '0.0001', nullable: true, help: 'Leave blank to use the daily supply charge. Set a lower amount to count a credit you expect, for example ZeroHero: 1.64 less the 1.00 credit = 0.64. A missed credit is not made up the next day.' },
  charge_by_time_target_soc: { label: 'Target charge level', unit: '%', min: 0, max: 100, ratio: true },
  charge_by_time_target_time: { label: 'Target time', type: 'time', help: 'Home Assistant local time.' },
  battery_capacity_wh: { label: 'Usable battery capacity', unit: 'Wh', min: 1 },
  max_charge_w: { label: 'Maximum battery charge power', unit: 'W', min: 1 },
  max_discharge_w: { label: 'Maximum battery discharge power', unit: 'W', min: 1 },
  max_grid_import_w: { label: 'Maximum grid import', unit: 'W', min: 0, blankIsZero: true, help: 'Blank or zero uses the system default.' },
  max_grid_export_w: { label: 'Maximum grid export', unit: 'W', min: 0, nullable: true, help: 'Leave blank to use the system limit. Zero prevents planned export.' },
  export_limit_enforced: { label: 'Export limit is enforced by my network or inverter', type: 'checkbox', coveredBy: 'powerwall_export_limit_kw', help: 'Leave this off unless your network or inverter physically holds export to the Maximum grid export value above. If it does not, the battery can export above that value.' },
  allow_grid_charge: { label: 'Allow optimiser to charge from grid', type: 'checkbox', help: 'Lets Smart Optimization plan battery charging from the grid. Separate from your battery’s own grid charging setting.' },
  max_grid_charge_price: { label: 'Maximum grid charge price', tariffUnit: true, min: 0, max: 5000, step: 'any', help: 'Never grid-charge the battery above this import price. Zero turns the cap off.' },
  min_export_price: { label: 'Minimum battery export price', tariffUnit: true, min: 0, max: 500, step: 'any', help: 'Never export from the battery below this feed-in price. Solar export is unchanged. Zero turns the floor off.' },
  block_battery_export: { label: 'Block battery export', type: 'checkbox', help: 'Keeps stored battery energy for your home. Solar can still export.' },
  grid_charge_soc_cap: { label: 'Grid charge ceiling', unit: '%', min: 0, max: 100, ratio: true },
  use_historical_ev_data: { label: 'Use historical car data', type: 'checkbox', requires: 'vehicle', help: 'Expects weekday car charging while the car is away. Live car data takes over when it returns.' },
  ev_integration: { label: 'Include PowerSync car charging plans', type: 'checkbox', requires: 'vehicle', help: 'Adds planned car charging to the battery plan.' },
  battery_efficiency_learning_enabled: { label: 'Learn battery efficiency', type: 'checkbox' },
  surplus_calculation: { label: 'Measure spare solar using', type: 'select', options: [['grid_based', 'Grid meter'], ['direct', 'Solar production and household load']] },
  household_buffer_kw: { label: 'Household buffer', unit: 'kW', min: 0, max: 5, step: 'any' },
  max_export_price_cents: { label: 'Maximum export price for solar charging', tariffUnit: true, min: 0, max: 200, step: 'any', help: 'Above this feed-in price, save spare solar for export.' },
  home_battery_minimum: { label: 'Minimum home battery before car charging', unit: '%', min: 0, max: 100 },
  sustained_surplus_minutes: { label: 'Start delay', unit: 'minutes', min: 1, max: 30 },
  stop_delay_minutes: { label: 'Stop delay', unit: 'minutes', min: 1, max: 30 },
  stop_on_battery_discharge: { label: 'Stop straight away if home battery is discharging', type: 'checkbox', help: 'For a Tesla set up as Tesla BLE (ESPHome) only. Skips the stop delay when spare solar is too low and the home battery is discharging. Ignored if PowerSync can also control the car through the cloud. Expect more stopping and starting on cloudy days.' },
  allow_parallel_charging: { label: 'Charge the car and home battery together', type: 'checkbox' },
  raise_rate_when_export_blocked: { label: 'Raise the car’s rate while export is blocked', type: 'checkbox', help: 'Tesla Powerwall only. When the export rule is never and the battery is full, or above 90% and charging slowly, tries the car at its highest rate, then lowers it to what solar covers. Each trial can briefly use grid or battery power.' },
  max_battery_charge_rate_kw: { label: 'Maximum home battery charge rate', unit: 'kW', min: 1, max: 30, step: 'any' },
  dual_vehicle_strategy: { label: 'Multiple car strategy', type: 'select', options: [['priority_first', 'Priority first'], ['even', 'Even split'], ['priority_only', 'Primary car only']] },
};
const PS_SETTING_EDITORS = {
  auto_update: { path: 'power_sync/auto_update/settings', entityScoped: true, fields: ['auto_update_time'] },
  optimizer: { path: 'power_sync/optimization/settings', fields: ['daily_supply_charge', 'cost_neutral_daily_target', 'charge_by_time_target_soc', 'charge_by_time_target_time', 'backup_reserve', 'battery_capacity_wh', 'max_charge_w', 'max_discharge_w', 'ev_integration', 'use_historical_ev_data', 'battery_efficiency_learning_enabled', 'allow_grid_charge', 'max_grid_charge_price', 'grid_charge_soc_cap', 'block_battery_export', 'min_export_price', 'max_grid_import_w', 'max_grid_export_w', 'export_limit_enforced'] },
  reserve: { path: 'power_sync/optimization/settings', fields: ['backup_reserve'] },
  cost_neutral: { path: 'power_sync/optimization/settings', fields: ['daily_supply_charge', 'cost_neutral_daily_target'] },
  charge_by_time: { path: 'power_sync/optimization/settings', fields: ['charge_by_time_target_soc', 'charge_by_time_target_time'] },
  solar: { path: 'power_sync/ev/solar_surplus_config', fields: ['surplus_calculation', 'home_battery_minimum', 'household_buffer_kw', 'max_export_price_cents', 'sustained_surplus_minutes', 'stop_delay_minutes', 'stop_on_battery_discharge', 'allow_parallel_charging', 'max_battery_charge_rate_kw', 'raise_rate_when_export_blocked', 'dual_vehicle_strategy'] },
};

// Car inputs only make sense once a vehicle or charger exists. The vehicles
// API lists provider vehicles; loadpoint status also lists standalone OCPP
// and Zaptec chargers. An unknown answer keeps the inputs, so a failed
// request never hides a saved setting.
function psHasVehicleOrCharger(hass) {
  const list = (data, key) => (data && data.success !== false && Array.isArray(data[key]) ? data[key] : null);
  return Promise.all([
    psApi(hass, 'power_sync/ev/vehicles'),
    psApi(hass, 'power_sync/ev/loadpoints/status'),
  ]).then(([vehicleData, loadpointData]) => {
    const vehicles = list(vehicleData, 'vehicles'), loadpoints = list(loadpointData, 'loadpoints');
    if (vehicles?.length || loadpoints?.length) return true;
    return vehicles === null || loadpoints === null;
  });
}

// The running optimizer reports an unset limit as null; the form saves it as 0.
function psSettingValues(data) {
  const values = { ...data, ...(data.config || {}) };
  for (const [key, f] of Object.entries(PS_SETTING_FIELDS)) {
    if (f.blankIsZero && values[key] === null) values[key] = 0;
  }
  return values;
}

// Lay fields out under the shared optimiser groups that HA Configure and the
// mobile app also use. Fields without a known group keep their editor order.
function psGroupedFieldsHtml(fields, schema, fieldHtml) {
  const groups = Array.isArray(schema?.groups) ? schema.groups : [];
  const groupOf = key => schema?.fields?.[key]?.group;
  if (!groups.length || !fields.some(groupOf)) return fields.map(fieldHtml).join('');
  const known = new Set(groups.map(g => g.key));
  const sections = groups
    .map(g => ({ title: g.title, keys: fields.filter(key => groupOf(key) === g.key) }))
    .filter(g => g.keys.length);
  const rest = fields.filter(key => !known.has(groupOf(key)));
  return sections.map(g => `<fieldset class="settings-group"><legend>${psEsc(g.title)}</legend>${g.keys.map(fieldHtml).join('')}</fieldset>`).join('')
    + rest.map(fieldHtml).join('');
}

class PsSettingsDialog extends HTMLElement {
  async open(hass, row, opener) {
    this._hass = hass;
    this._tariffUnit = row.tariffUnit || 'minor currency units/kWh';
    const editor = PS_SETTING_EDITORS[row.editor];
    this._editor = { ...editor, path: editor.path + (editor.entityScoped ? `?entity_id=${encodeURIComponent(row.entity)}` : '') };
    this._opener = opener;
    this._owner = opener.closest('ps-settings-card, ps-optimizer-card') || opener.getRootNode().host;
    this.innerHTML = `<dialog class="settings-dialog" aria-labelledby="settings-title"><header><h2 id="settings-title">${psEsc(row.label)}</h2><button type="button" class="btn quiet" data-close aria-label="Close settings">×</button></header><p class="hint">${psEsc(row.help || '')}</p><div data-body role="status">Loading settings…</div><p class="settings-error" role="alert" hidden></p><footer><button type="button" class="btn quiet" data-close>Cancel</button><button type="submit" form="ps-settings-form" class="btn primary" data-save disabled>Save changes</button></footer></dialog>`;
    const dialog = this.querySelector('dialog');
    this._dialog = dialog;
    dialog.addEventListener('cancel', e => { if (this._saving) e.preventDefault(); });
    dialog.addEventListener('keydown', e => {
      if (e.key !== 'Tab') return;
      const controls = [...dialog.querySelectorAll('button:not(:disabled), input:not(:disabled), select:not(:disabled)')];
      const active = dialog.getRootNode().activeElement;
      if (!controls.length) { e.preventDefault(); return; }
      if (e.shiftKey && active === controls[0]) { e.preventDefault(); controls.at(-1).focus(); }
      else if (!e.shiftKey && active === controls.at(-1)) { e.preventDefault(); controls[0].focus(); }
    });
    dialog.addEventListener('close', () => {
      const focusTarget = this._opener?.isConnected ? this._opener : (opener.dataset.editor != null ? this._owner?.querySelector(`[data-editor="${opener.dataset.editor}"]`) : this._owner?.shadowRoot?.querySelector('[data-action="configure-solar"]'));
      this.remove();
      focusTarget?.focus();
    });
    this.querySelectorAll('[data-close]').forEach(btn => btn.addEventListener('click', () => dialog.close()));
    dialog.showModal();
    try {
      const data = await this._load();
      if (!this.isConnected) return;
      this._values = psSettingValues(data);
      const schema = data.settings_schema?.fields;
      this._fields = this._editor.fields.filter(key => key in this._values && (!schema || key in schema));
      const limitKw = this._values.powerwall_export_limit_kw;
      const limitCovers = this._fields.some(key => this._isCovered(key));
      this._fields = this._fields.filter(key => !this._isCovered(key));
      const { fields, hidden } = await this._gateFields(this._fields);
      if (!this.isConnected) return;
      this._fields = fields;
      const carHint = hidden ? '<p class="hint">Car charging settings appear here once a vehicle or charger is set up.</p>' : '';
      const limitHint = limitCovers ? `<p class="hint">Your Powerwall holds export to its own ${psEsc(+Number(limitKw).toFixed(2))} kW limit, so you do not need to confirm that your network or inverter enforces it. That option appears here if the Powerwall limit is removed.</p>` : '';
      this.querySelector('[data-body]').innerHTML = this._fields.length
        ? `<form id="ps-settings-form" class="settings-fields">${psGroupedFieldsHtml(this._fields, data.settings_schema, key => this._fieldHtml(key))}${limitHint}${carHint}</form>`
        : '<p class="hint">No configurable options are available for this system.</p>';
      this.querySelector('[data-body]').removeAttribute('role');
      this.querySelector('form')?.addEventListener('submit', e => { e.preventDefault(); this._save(); });
      this.querySelector('[data-save]').disabled = !this._fields.length;
    } catch (err) { this.querySelector('[data-body]').textContent = ''; this._error(`Could not load settings: ${err?.body?.error || err?.body?.message || err.message || err}`); }
  }

  // The Powerwall's own limit already does this setting's job. A setting that
  // is on stays visible so it can still be turned off.
  _isCovered(key) {
    const source = PS_SETTING_FIELDS[key]?.coveredBy;
    return !!source && this._values[source] != null && !this._values[key];
  }

  // Drop inputs whose prerequisite is missing. A setting that is already on
  // stays visible so it can still be turned off.
  async _gateFields(fields) {
    if (!fields.some(key => PS_SETTING_FIELDS[key]?.requires === 'vehicle')) return { fields, hidden: false };
    const hasVehicle = await psHasVehicleOrCharger(this._hass);
    const kept = fields.filter(key => PS_SETTING_FIELDS[key]?.requires !== 'vehicle' || hasVehicle || !!this._values?.[key]);
    return { fields: kept, hidden: kept.length < fields.length };
  }

  async _load() {
    const data = await this._hass.callApi('GET', this._editor.path);
    if (!data || data.success === false) throw new Error(data?.error || 'Settings are unavailable.');
    return data;
  }

  _fieldHtml(key) {
    const f = PS_SETTING_FIELDS[key], value = this._values[key];
    const unit = f.tariffUnit ? this._tariffUnit : f.dailyUnit ? psDailyUnit(this._hass) : f.unit;
    const label = psEsc(f.label + (unit ? ` (${unit})` : ''));
    const help = f.help ? `<small>${psEsc(f.help)}</small>` : '';
    const attrs = `name="${key}" id="setting-${key}"`;
    if (f.type === 'checkbox') {
      return `<label class="row2 settings-check" for="setting-${key}"><span class="lab">${label}${help}</span><input class="settings-checkbox" type="checkbox" ${attrs} ${value ? 'checked' : ''}></label>`;
    }
    const input = f.type === 'select'
      ? `<select class="pick" ${attrs}>${f.options.map(([v, text]) => `<option value="${psEsc(v)}" ${v === value ? 'selected' : ''}>${psEsc(text)}</option>`).join('')}</select>`
      : `<input class="pick" type="${f.type || 'number'}" ${attrs} value="${psEsc(value ?? '')}" ${f.nullable || f.blankIsZero ? '' : 'required'} ${f.min == null ? '' : `min="${f.min}"`} ${f.max == null ? '' : `max="${f.max}"`} step="${f.step || (f.type === 'time' ? 60 : 1)}">`;
    return `<label class="field" for="setting-${key}"><span class="lab">${label}${help}</span>${input}</label>`;
  }

  _changes() {
    const patch = {}, expected = {};
    for (const key of this._fields) {
      const f = PS_SETTING_FIELDS[key], input = this.querySelector(`[name="${key}"]`);
      const value = f.type === 'checkbox' ? input.checked : input.value === '' && f.nullable ? null : !f.type ? Number(input.value) : input.value;
      if (value === this._values[key]) continue;
      if (!f.type && value !== null && !Number.isFinite(value)) throw new Error(`${f.label} must be a number.`);
      patch[key] = f.ratio && value !== null ? value / 100 : value;
      expected[key] = value;
    }
    return { patch, expected };
  }

  _error(message) {
    const el = this.querySelector('[role="alert"]');
    el.textContent = message;
    el.hidden = false;
  }

  _busy(saving) {
    this._saving = saving;
    this.querySelectorAll('button, input, select').forEach(el => { el.disabled = saving; });
    this.querySelector('[data-save]').textContent = saving ? 'Saving…' : 'Save changes';
  }

  async _save() {
    if (this._saving || !this.querySelector('form').reportValidity()) return;
    this.querySelector('[role="alert"]').hidden = true;
    try {
      const { patch, expected } = this._changes();
      if (!Object.keys(patch).length) { this._dialog.close(); return; }
      this._busy(true);
      const result = await this._hass.callApi('POST', this._editor.path, patch);
      if (!result || result.success === false) throw new Error(result?.error || 'The settings update was rejected.');
      const data = await this._load();
      const saved = psSettingValues(data);
      if (Object.keys(expected).some(key => saved[key] !== expected[key])) {
        throw new Error('The saved values could not be confirmed. Check the settings before saving again.');
      }
      // Other cards must not keep the pre-save optimizer payload.
      psApiCache.clear();
      this.dispatchEvent(new CustomEvent('ps-settings-saved', { detail: this._editor.path, bubbles: true, composed: true }));
      this.dispatchEvent(new CustomEvent('ps-toast', { detail: 'Settings saved', bubbles: true, composed: true }));
      this._dialog.close();
    } catch (err) { this._error(err?.body?.error || err?.body?.message || err?.message || String(err)); }
    finally { if (this.isConnected) this._busy(false); }
  }
}

function psOpenSettings(root, hass, row, opener) {
  if (root.querySelector('ps-settings-dialog')) return;
  const dialog = document.createElement('ps-settings-dialog');
  // Keep the modal outside movable cards so responsive reflow preserves it.
  root.appendChild(dialog);
  dialog.open(hass, row, opener);
}

// Switch, select and number rows bound to entities. Config: { rows: [{ kind:
// 'switch'|'select'|'number', entity, label, help?, labels?: {option: text},
// zeroLabel?, unit? }] }.
let psSettingsCardId = 0;
class PsSettingsCard extends PsCardBase {
  constructor() {
    super();
    this._settingsId = ++psSettingsCardId;
    this.addEventListener('click', e => this._onClick(e));
    this.addEventListener('change', e => this._onChange(e));
  }

  _signature() {
    return (this._config.rows || []).map(r => {
      const s = this._hass?.states?.[r.entity];
      return s ? `${s.state}|${s.last_updated}` : '-';
    }).join(';');
  }

  _render() {
    const rows = (this._config.rows || []).filter(r => psState(this._hass, r.entity));
    if (!rows.length) {
      this.innerHTML = '<p class="empty">None of these settings are available right now.</p>';
      return;
    }
    const html = this._rowsHtml(rows);
    const list = this.querySelector('.switch-list');
    if (list) list.innerHTML = html;
    else this.innerHTML = `<div class="switch-list">${html}</div>`;
  }

  _rowsHtml(rows) { return rows.map(r => this._rowHtml(r)).join(''); }

  // One entity row. `blocked` names a requirement the backend would refuse
  // turning the switch on over; `locked` a reason it refuses any change.
  // Either way the switch is disabled and the reason shown.
  _rowHtml(r, { blocked = '', note = '', locked = '' } = {}) {
    const hass = this._hass;
    const i = this._config.rows.indexOf(r);
    const s = psState(hass, r.entity);
    if (!s) return '';
    const unavailable = s.state === 'unavailable';
    const help = r.help ? `<small>${psEsc(r.help)}</small>` : '';
    const extra = `${blocked || locked ? `<small class="req">${psEsc(locked || blocked)}</small>` : ''}${note ? `<small class="note">${psEsc(note)}</small>` : ''}`;
    const label = psEsc(r.label || psFriendly(hass, r.entity));
    const labelHtml = r.editor && PS_SETTING_EDITORS[r.editor]
      ? `<button type="button" class="lab settings-open" id="set-${this._settingsId}-${i}" data-editor="${i}" aria-haspopup="dialog">${label}<span class="settings-chevron" aria-hidden="true">›</span>${help}${extra}</button>`
      : `<span class="lab" id="set-${this._settingsId}-${i}">${label}${help}${extra}</span>`;
    // A settings dialog with no control of its own.
    if (r.kind === 'link') return `<div class="row2">${labelHtml}</div>`;
    if (r.kind === 'switch') {
      const on = s.state === 'on';
      // Turning a control off is never refused, so only block turning it on.
      const disabled = unavailable || !!locked || (!!blocked && !on);
      return `<div class="row2">${labelHtml}<button type="button" class="switch" role="switch" aria-checked="${on}" aria-labelledby="set-${this._settingsId}-${i}" data-i="${i}" ${disabled ? 'disabled' : ''}></button></div>`;
    }
    if (r.kind === 'select') {
      const options = Array.isArray(s.attributes?.options) ? s.attributes.options : [];
      const text = o => psEsc(r.labels?.[o] || o);
      if (options.length && options.length <= 3) {
        return `<div class="field"><span class="lab" id="set-${this._settingsId}-${i}">${label}</span><div class="seg" style="--n:${options.length}" role="group" aria-labelledby="set-${this._settingsId}-${i}">${options.map(o => `<button type="button" data-i="${i}" data-opt="${psEsc(o)}" aria-pressed="${o === s.state}" ${unavailable ? 'disabled' : ''}>${text(o)}</button>`).join('')}</div></div>`;
      }
      return `<div class="row2"><span class="lab" id="set-${this._settingsId}-${i}">${label}${help}</span><select class="pick" data-i="${i}" aria-labelledby="set-${this._settingsId}-${i}" ${unavailable ? 'disabled' : ''}>${options.map(o => `<option value="${psEsc(o)}" ${o === s.state ? 'selected' : ''}>${text(o)}</option>`).join('')}</select></div>`;
    }
    if (r.kind === 'number') {
      const v = Number(s.state);
      const min = Number(s.attributes?.min ?? 0), max = Number(s.attributes?.max ?? 100);
      const unit = r.unit ?? s.attributes?.unit_of_measurement ?? '';
      const shown = !Number.isFinite(v) ? '—' : (v === 0 && r.zeroLabel) ? r.zeroLabel : `${+v.toFixed(2)}${unit === '%' ? '%' : unit ? ` ${unit}` : ''}`;
      return `<div class="row2"><span class="lab" id="set-${this._settingsId}-${i}">${label}${help}</span><div class="stepper" role="group" aria-labelledby="set-${this._settingsId}-${i}"><button type="button" data-i="${i}" data-d="-1" aria-label="Lower ${label}" ${unavailable || v <= min ? 'disabled' : ''}>−</button><output class="num">${psEsc(shown)}</output><button type="button" data-i="${i}" data-d="1" aria-label="Raise ${label}" ${unavailable || v >= max ? 'disabled' : ''}>+</button></div></div>`;
    }
    return '';
  }

  _onClick(e) {
    // Dialog events belong to its draft, never to the underlying card.
    if (e.target.closest('ps-settings-dialog')) return;
    const opener = e.target.closest('button[data-editor]');
    if (opener) {
      psOpenSettings(this.getRootNode(), this._hass, this._config.rows[Number(opener.dataset.editor)], opener);
      return;
    }
    const btn = e.target.closest('button[data-i]');
    if (!btn || btn.disabled) return;
    const r = this._config.rows[Number(btn.dataset.i)];
    if (!r) return;
    if (r.kind === 'switch') {
      const on = btn.getAttribute('aria-checked') === 'true';
      btn.setAttribute('aria-checked', String(!on));
      this._call('homeassistant', on ? 'turn_off' : 'turn_on', { entity_id: r.entity });
    } else if (r.kind === 'select' && btn.dataset.opt != null) {
      this._call('select', 'select_option', { entity_id: r.entity, option: btn.dataset.opt });
    } else if (r.kind === 'number') {
      const s = psState(this._hass, r.entity);
      const step = Number(s.attributes?.step) || 1;
      const min = Number(s.attributes?.min ?? 0), max = Number(s.attributes?.max ?? 100);
      const next = Math.max(min, Math.min(max, (Number(s.state) || 0) + step * (r.stepMultiplier || 1) * Number(btn.dataset.d)));
      this._call('number', 'set_value', { entity_id: r.entity, value: next });
    }
  }

  _onChange(e) {
    if (e.target.closest('ps-settings-dialog')) return;
    const sel = e.target.closest('select[data-i]');
    if (!sel) return;
    const r = this._config.rows[Number(sel.dataset.i)];
    if (r) this._call('select', 'select_option', { entity_id: r.entity, option: sel.value });
  }
}

// What HA optimiser access means for turning Smart Optimization on. Mirrors
// OptimizationEnabledSwitch.async_turn_on: it re-checks access and resumes a
// resumable entry itself, and refuses while access is unavailable or controls
// are still being restored. `blocked` disables the switch; `note` explains a
// switch that still works.
function psOptimizerAccess(licensing) {
  const l = licensing && typeof licensing === 'object' ? licensing : null;
  if (!l || l.can_optimize !== false) return { blocked: '', note: '', paused: '' };
  const where = 'Open PowerSync integration options → HA optimiser access.';
  if (l.recovery_pending) {
    return { blocked: `PowerSync is restoring its battery controls. ${where}`, note: '', paused: 'restoring its battery controls' };
  }
  if (l.requires_resume && (l.would_allow || l.enforcement_mode === 'shadow')) {
    return { blocked: '', note: 'Turning this on resumes optimisation after an interruption.', paused: 'waiting to resume after an interruption' };
  }
  if (l.access_state === 'checking') {
    return { blocked: '', note: 'Checking HA optimiser access.', paused: 'checking HA optimiser access' };
  }
  const reason = l.access_state === 'expired' ? 'HA optimiser access has expired.'
    : l.access_state === 'installation_revoked' ? 'This HA server’s pairing was revoked.'
    : l.access_state === 'unpaired' ? 'This HA server isn’t paired with a PowerSync account.'
    : 'Needs HA optimiser access.';
  return { blocked: `${reason} ${where}`, note: '', paused: 'waiting for HA optimiser access' };
}

// MonitoringModeSwitch refuses to turn off on a connection that can never
// accept commands, and says so in its attributes.
function psMonitoringLock(state) {
  if (state?.attributes?.locked_on !== true) return '';
  if (state.attributes.locked_reason === 'electricity_plan') {
    return 'Always on: Tesla Electric’s plan terms allow monitoring only.';
  }
  return state.attributes.locked_reason === 'telemetry_only_connection'
    ? 'Always on: this battery connection is read-only.'
    : 'Always on for this battery connection.';
}

// Battery goals are one choice: the backend keeps Profit Max and Cost Neutral
// mutually exclusive, and Standard is neither.
const PS_OPT_GOALS = [
  { id: 'standard', title: 'Standard', desc: 'Plans for the lowest overall cost, charging and exporting when prices make it worthwhile and keeping charge for later.' },
  { id: 'profit', title: 'Profit Max', desc: 'Exports whenever it earns more than it costs.' },
  { id: 'neutral', title: 'Cost Neutral', desc: 'Exports only until today’s costs are covered, then keeps the battery for the home.' },
];

// Profit Max solar-export refusals from the coordinator's capability check
// that the owner can fix in settings.
const PS_PROFIT_MAX_REQ = {
  export_limit_not_configured: 'Solar export stays off until you set a maximum grid export in Smart Optimization settings.',
  zero_export_site: 'Your maximum grid export is 0 kW, so solar can’t be exported.',
  battery_limits_unknown: 'Set battery capacity and charge power in Smart Optimization settings.',
};

// Cost Neutral progress for today, from the latest plan.
const PS_COST_NEUTRAL_STATUS = {
  paused_for_away_mode: 'Paused while Away Mode is on. The plan exports down to your reserve whenever it pays.',
  pending_solve: 'Waiting for the next plan.',
  covered: 'Planned battery exports cover the rest of today’s costs.',
  already_covered_by_measured_or_natural_export: 'Today’s costs are already covered, so no battery export is needed.',
  no_eligible_export_slots_before_midnight: 'No export windows are left today.',
  site_or_network_export_limit: 'The site export limit leaves no room for battery export.',
  battery_or_reserve_limit: 'The battery is at its reserve floor.',
  insufficient_eligible_capacity: 'Not enough spare battery to cover all of today’s costs.',
};

// Switch states update as soon as a goal changes; the cached optimiser
// payload is the fallback when a switch entity is missing.
function psOptimizerGoal(hass, en, data) {
  const neutral = psState(hass, en.costNeutral)?.state, profit = psState(hass, en.profitMax)?.state;
  if (neutral === 'on' || (!neutral && data?.cost_neutral_enabled)) return 'neutral';
  if (profit === 'on' || (!profit && (data?.profit_max_mode || data?.profit_max_enabled))) return 'profit';
  return 'standard';
}

// A switch's own state, or null when it can't say (missing or unavailable).
function psSwitchOn(hass, entity) {
  const state = psState(hass, entity)?.state;
  return state === 'on' ? true : state === 'off' ? false : null;
}

// Whether Smart Optimization is on. The switch updates as soon as it is
// changed; the cached optimiser payload can lag by up to a minute.
function psOptimizerOn(hass, en, data) {
  return psSwitchOn(hass, en.enabled) ?? (data?.enabled === true);
}

// One plain sentence saying what the optimiser is doing. Live switch states
// win over the cached payload, which can lag a change by up to a minute.
function psOptimizerStatus(hass, en, data) {
  const enabledState = psState(hass, en.enabled);
  if (!data && !enabledState) return 'Checking optimiser status…';
  const access = psOptimizerAccess(data?.licensing);
  const enabled = psOptimizerOn(hass, en, data);
  const monitoring = psSwitchOn(hass, en.monitoring) ?? !!data?.monitoring_mode;
  // The switch reads off while access is paused, but the saved setting is on.
  if (access.paused && (enabled || data?.enabled === true)) return `Smart Optimization is paused, ${access.paused}.`;
  if (!enabled) return 'Smart Optimization is off. The battery follows its own settings.';
  if (monitoring) return 'Smart Optimization is planning only. Monitoring mode is on, so no battery commands are sent.';
  const goal = PS_OPT_GOALS.find(g => g.id === psOptimizerGoal(hass, en, data));
  const stale = data?.is_stale || data?.optimization_status === 'stale' ? ' The plan is out of date.' : '';
  return `Smart Optimization is controlling the battery, aiming for ${goal.title}.${stale}`;
}

// Why the planned charge/export is not being applied (gateway, EV reservation...).
const PS_COMMAND_FAILURE_TEXT = {
  gateway_unreachable: 'Gateway unreachable',
  ev_headroom_reserved: 'EV reservation held',
  managed_ev_charging: 'Car charging, battery held',
  monitoring_mode: 'Monitoring mode',
};
function psCommandFailureChip(failure) {
  if (!failure || typeof failure !== 'object') return '';
  const label = failure.command === 'force_discharge' ? 'Export blocked' : 'Charge blocked';
  const text = PS_COMMAND_FAILURE_TEXT[failure.reason] || 'Command refused';
  return `<span class="chip am" title="${psEsc(failure.message || text)}"><span>${label}</span><b>${psEsc(text)}</b></span>`;
}

// Smart Optimization, Monitoring, battery goal, Charge by time, fine tuning
// and updates. Config: { entities: { enabled, monitoring, profitMax,
// costNeutral, chargeByTime }, rows: [settings-card rows, with `group`:
// 'main' | 'goal' | 'tuning' | 'updates'] }. Every control calls the same
// switch services as before; only the presentation is grouped.
// Controlled Calibration lowers the optimiser reserve while it drains the
// Powerwall. Say so on its row, with the drain target and refill window.
function psCalibrationReserveNote(state) {
  const a = state?.attributes;
  if (!a || a.reserve_override_active !== true) return '';
  const when = v => {
    const d = v ? new Date(v) : null;
    return d && !isNaN(d) ? d.toLocaleString([], { weekday: 'short', hour: '2-digit', minute: '2-digit' }) : '';
  };
  const start = when(a.refill_start), end = when(a.refill_end);
  const normal = Number.isFinite(a.normal_reserve_percent) ? ` (normally ${a.normal_reserve_percent}%)` : '';
  const window = start ? `, then refill ${start}${end ? `–${end}` : ''}` : '';
  return `Reserve temporarily ${a.override_reserve_percent}%${normal}: draining to ${a.drain_target_percent}%${window}`;
}

class PsOptimizerCard extends PsSettingsCard {
  _signature() {
    const data = psApiPeek('power_sync/optimization');
    const l = data?.licensing || {};
    const en = this.ents;
    const ids = [en.profitMax, en.costNeutral].map(id => {
      const s = this._hass?.states?.[id];
      return s ? `${s.state}|${s.last_updated}` : '-';
    }).join(';');
    return [super._signature(), ids, data?.enabled, data?.monitoring_mode, data?.profit_max_mode, data?.cost_neutral_enabled,
      data?.cost_neutral?.reason, data?.profit_max_solar_export?.capability?.reason, data?.is_stale, data?.optimization_status,
      data?.config?.charge_by_time_target_soc, data?.config?.charge_by_time_target_time,
      l.can_optimize, l.access_state, l.requires_resume, l.recovery_pending, l.would_allow, l.enforcement_mode,
      // Re-render once per cache lifetime so _api() refetches access and goal
      // status even when no other card on the board reads the optimiser API.
      Math.floor(Date.now() / PS_API_TTL_MS)].join('|');
  }

  _render() {
    const hass = this._hass, en = this.ents;
    const data = this._api('power_sync/optimization');
    const rows = (this._config.rows || []).filter(r => psState(hass, r.entity));
    const group = g => rows.filter(r => (r.group || 'tuning') === g);
    const access = psOptimizerAccess(data?.licensing);
    const main = group('main').map(r => this._rowHtml(r, r.entity === en.enabled ? { blocked: access.blocked, note: access.note }
      : r.entity === en.monitoring ? { locked: psMonitoringLock(psState(hass, en.monitoring)) } : {})).join('');
    const goals = this._goalsHtml(data);
    const goalRows = group('goal').map(r => this._rowHtml(r, r.entity === en.chargeByTime ? { note: this._chargeByTimeNote(data) } : {})).join('');
    const tuning = group('tuning').map(r => this._rowHtml(r, { note: psCalibrationReserveNote(psState(hass, r.entity)) })).join('');
    const updates = this._rowsHtml(group('updates'));
    const optimiserOn = psOptimizerOn(hass, en, data);
    const section = (key, title, body, hint = '') => (body
      ? `<section class="opt-section" aria-labelledby="opt-${this._settingsId}-${key}"><h3 class="opt-h" id="opt-${this._settingsId}-${key}">${title}</h3>${hint ? `<p class="hint">${hint}</p>` : ''}${body}</section>`
      : '');
    this.innerHTML = `<p class="opt-status" role="status">${psEsc(psOptimizerStatus(hass, en, data))}</p>`
      + (main ? `<div class="switch-list">${main}</div>` : '')
      + section('goal', 'Battery goal', `${goals}${goalRows ? `<div class="switch-list">${goalRows}</div>` : ''}`,
        optimiserOn ? '' : 'Saved now, used when Smart Optimization is on.')
      + section('tuning', 'Fine tuning', tuning ? `<div class="switch-list">${tuning}</div>` : '')
      + section('updates', 'Updates', updates ? `<div class="switch-list">${updates}</div>` : '');
    if (!main && !goals && !goalRows && !tuning && !updates) this.innerHTML = '<p class="empty">None of these settings are available right now.</p>';
  }

  _goalsHtml(data) {
    const hass = this._hass, en = this.ents;
    const profit = psState(hass, en.profitMax), neutral = psState(hass, en.costNeutral);
    if (!profit && !neutral) return '';
    const current = psOptimizerGoal(hass, en, data);
    const options = PS_OPT_GOALS.filter(g => (g.id === 'profit' ? profit : g.id === 'neutral' ? neutral : true));
    const html = options.map(g => {
      const state = g.id === 'profit' ? profit : g.id === 'neutral' ? neutral : null;
      // Standard turns the other goals off, so it needs one that can change.
      const disabled = state ? state.state === 'unavailable'
        : [profit, neutral].filter(Boolean).every(s => s.state === 'unavailable');
      const on = g.id === current;
      let detail = '';
      if (on && g.id === 'profit') detail = PS_PROFIT_MAX_REQ[data?.profit_max_solar_export?.capability?.reason] || '';
      if (on && g.id === 'neutral' && psOptimizerOn(hass, en, data)) detail = PS_COST_NEUTRAL_STATUS[data?.cost_neutral?.reason] || '';
      const detailClass = g.id === 'profit' ? 'req' : 'note';
      return `<button type="button" class="opt-goal" aria-pressed="${on}" data-goal="${g.id}" ${disabled ? 'disabled' : ''}>`
        + `<span class="opt-goal-t">${psEsc(g.title)}${on ? '<span class="pill on">On</span>' : ''}</span>`
        + `<small>${psEsc(g.desc)}</small>${detail ? `<small class="${detailClass}">${psEsc(detail)}</small>` : ''}`
        + `${disabled ? '<small class="req">Unavailable right now.</small>' : ''}</button>`;
    }).join('');
    return `<div class="opt-goals" role="group" aria-labelledby="opt-${this._settingsId}-goal">${html}</div>`;
  }

  _chargeByTimeNote(data) {
    const soc = Number(data?.config?.charge_by_time_target_soc);
    const time = data?.config?.charge_by_time_target_time;
    return Number.isFinite(soc) && time ? `Target: ${Math.round(soc)}% by ${time}.` : '';
  }

  _onClick(e) {
    if (e.target.closest('ps-settings-dialog')) return;
    const goal = e.target.closest('button[data-goal]');
    if (!goal) { super._onClick(e); return; }
    if (goal.disabled || goal.getAttribute('aria-pressed') === 'true') return;
    const en = this.ents;
    this.querySelectorAll('button[data-goal]').forEach(b => b.setAttribute('aria-pressed', String(b === goal)));
    const id = goal.dataset.goal;
    // The backend switches Profit Max and Cost Neutral off together, so a
    // goal only ever turns one switch on, and Standard turns the others off.
    if (id === 'profit') this._call('homeassistant', 'turn_on', { entity_id: en.profitMax });
    else if (id === 'neutral') this._call('homeassistant', 'turn_on', { entity_id: en.costNeutral });
    else {
      // Turn off every goal switch, not only those HA reports as on: a goal
      // chosen a moment ago may not have reported its new state yet. Turning
      // off a goal that is already off changes nothing in the backend.
      for (const entity of [en.profitMax, en.costNeutral]) {
        const state = psState(this._hass, entity)?.state;
        if (state && state !== 'unavailable') this._call('homeassistant', 'turn_off', { entity_id: entity });
      }
    }
  }
}

// Frontend cards that some fallback cards need.
class PsMissingCards extends PsCardBase {
  _signature() { return JSON.stringify(this._config.missing || []); }
  _render() {
    const missing = this._config.missing || [];
    const optional = this._config.optional || [];
    this.innerHTML = `
      ${missing.length ? '<div class="callout amber"><b>Some cards need extra frontend cards</b><span>Install these from HACS, Frontend, then refresh your browser.</span></div>' : ''}
      ${optional.length ? '<div class="callout cyan"><b>Optional frontend cards</b><span>These add extra cards for custom dashboards.</span></div>' : ''}
      <dl class="kv">${[...missing, ...optional].map(c => `<dt>${psEsc(c.name)}</dt><dd class="txt">${psEsc(c.hacs)}</dd>`).join('')}</dl>`;
  }
}

// ─── Right now ───────────────────────────────────────────────────

// A force mode is also used by the optimiser and automations. Only the
// recorded command source can identify who requested it; an enabled plan
// does not establish ownership of an active battery command.
function psBatteryControl(modeState) {
  const request = modeState?.attributes?.battery_control_mode === 'idle' ? 'Idle' : {
    force_charge: 'Charge', force_discharge: 'Discharge',
    hold_soc: 'Battery hold', self_consumption: 'Self-consumption',
  }[modeState?.state];
  if (!request) return null;
  const rawSource = modeState?.attributes?.control_source;
  const source = typeof rawSource === 'string' ? rawSource.trim().toLowerCase() : '';
  const origins = {
    optimizer: ['Optimiser control', ' by the optimiser', 'on'],
    user: ['Manual override', ' manually', 'override'],
    manual: ['Manual override', ' manually', 'override'],
    automation: ['Automation control', ' by an automation', 'mon'],
    aemo_spike: ['Price spike control', ' by the price spike automation', 'mon'],
  };
  const [label, attribution, pill] = Object.hasOwn(origins, source)
    ? origins[source] : ['Battery control active', '', 'override'];
  return {label, pill, message: `${request} requested${attribution}.`};
}

// The current marginal export value uses the same observed allowance as daily
// earnings, including solar export. Forecast/optimizer quota is not metering.
function psLiveExportRate(hass, en, now) {
  const price = psState(hass, en.exportPrice);
  const earnings = psState(hass, en.exportEarnings);
  const attrs = earnings?.attributes || {};
  const bonus = attrs.export_bonus;
  const result = { minor: psMinor(hass, en.exportPrice), unit: psMinorUnit(hass), qualifier: '' };
  if (!bonus) return result;
  const unknown = () => ({ ...result, qualifier: Number.isFinite(result.minor)
    ? ' (base rate; bonus unknown)' : ' (rate unknown)' });
  const timeZone = hass?.config?.time_zone;
  if (!timeZone) return unknown();
  let parts;
  try {
    parts = Object.fromEntries(new Intl.DateTimeFormat('en-CA', {
      timeZone, year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
    }).formatToParts(now).map(p => [p.type, p.value]));
  } catch (_) { return unknown(); }
  const validTime = v => typeof v === 'string' && /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(v);
  if (!validTime(bonus.window_start) || !validTime(bonus.window_end)) return unknown();
  const clock = `${parts.hour}:${parts.minute}`;
  const active = bonus.window_start < bonus.window_end
    ? clock >= bonus.window_start && clock < bonus.window_end
    : clock >= bonus.window_start || clock < bonus.window_end;
  if (!active) return result;
  const day = `${parts.year}-${parts.month}-${parts.day}`;
  const observed = typeof bonus.observed_at === 'string' ? Date.parse(bonus.observed_at) : NaN;
  const currency = price?.attributes?.currency;
  // Match the accumulator's six-minute staleness guard. Missing/partial or
  // prior-day history must not promise that premium quota remains available.
  if (earnings?.state === 'unavailable' || bonus.day !== day
      || !Number.isFinite(observed) || now < observed || now - observed >= 360000
      || attrs.export_bonus_coverage !== 'complete'
      || attrs.coverage !== 'complete'
      || typeof bonus.remaining_kwh !== 'number' || !Number.isFinite(bonus.remaining_kwh)
      || bonus.remaining_kwh < 0
      || typeof bonus.total_rate !== 'number' || !Number.isFinite(bonus.total_rate)
      || !currency || currency !== attrs.currency || !Number.isFinite(result.minor)) return unknown();
  result.unit = psMinorUnit({ config: { currency } });
  if (bonus.remaining_kwh > 0) result.minor = Math.max(result.minor, bonus.total_rate * 100);
  return result;
}

// Configured offer only: this never asserts that measured quota remains, or
// reconstructs historical earnings. Planned rates come from export_value_price.
function psExportOffer(hass, en) {
  const attrs = psState(hass, en.exportEarnings)?.attributes || {};
  const b = attrs.export_bonus;
  const time = v => typeof v === 'string' && /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(v);
  if (!b || !time(b.window_start) || !time(b.window_end)
      || typeof b.cap_kwh !== 'number' || !Number.isFinite(b.cap_kwh) || b.cap_kwh <= 0
      || typeof b.total_rate !== 'number' || !Number.isFinite(b.total_rate) || b.total_rate <= 0
      || !attrs.currency || attrs.currency !== hass?.config?.currency) return null;
  return b;
}

function psExportOfferHtml(hass, offer) {
  if (!offer) return '';
  return `<p class="hint"><b>Super Export offer: ${psFix(offer.total_rate * 100)} ${psEsc(psMinorUnit(hass))}/kWh total</b>, ${psEsc(offer.window_start)}–${psEsc(offer.window_end)} (site time), for the first ${psFix(offer.cap_kwh)} kWh/day shared by solar and battery export. The base tariff applies after the allowance. Planned export values use the shared allowance; actual earnings depend on measured export.</p>`;
}

// ─── Today's weather (Right now chip) ────────────────────────────

const PS_WX_PATH = 'power_sync/weather/today';
const PS_WX_TTL_MS = 10 * 60_000;
const PS_WX_LABEL = {
  'clear-night': 'Clear', cloudy: 'Cloudy', exceptional: 'Severe weather', fog: 'Fog', hail: 'Hail',
  lightning: 'Thunderstorms', 'lightning-rainy': 'Thunderstorms and rain', partlycloudy: 'Partly cloudy',
  pouring: 'Heavy rain', rainy: 'Rain', snowy: 'Snow', 'snowy-rainy': 'Sleet', sunny: 'Sunny',
  windy: 'Windy', 'windy-variant': 'Windy and cloudy',
};
const PS_WX_SUN = '<circle cx="12" cy="12" r="4.6" fill="var(--yellow)"/><g stroke="var(--yellow)" stroke-width="1.7" stroke-linecap="round"><path d="M12 2.5v2M12 19.5v2M2.5 12h2M19.5 12h2M5.3 5.3l1.4 1.4M17.3 17.3l1.4 1.4M5.3 18.7l1.4-1.4M17.3 6.7l1.4-1.4"/></g>';
const PS_WX_CLOUD = '<path d="M8.5 20.5h9.2a3.6 3.6 0 0 0 .4-7.2 5 5 0 0 0-9.4 1.2 3 3 0 0 0-.2 6z" fill="var(--fg-2)" opacity=".92"/>';
const PS_WX_RAIN = '<g stroke="var(--cyan)" stroke-width="1.6" stroke-linecap="round"><path d="M10 22.5l-.8 1.3M14 22.5l-.8 1.3M18 22.5l-.8 1.3"/></g>';
const PS_WX_MOON = '<path d="M15.5 3.5a8.5 8.5 0 1 0 5 13.4 7 7 0 0 1-5-13.4z" fill="var(--fg-2)"/>';
function psWxIcon(condition, night) {
  const svg = body => `<svg viewBox="0 0 24 24" aria-hidden="true">${body}</svg>`;
  if (condition === 'clear-night' || (night && (condition === 'sunny' || !condition))) return svg(PS_WX_MOON);
  if (condition === 'sunny' || !condition) return svg(PS_WX_SUN);
  if (condition === 'partlycloudy') {
    return svg(night ? '<path d="M11 2.5a6 6 0 1 0 4 10.4 5 5 0 0 1-4-10.4z" fill="var(--fg-2)" opacity=".7"/>' + PS_WX_CLOUD
      : '<g transform="translate(-3 -3) scale(.85)">' + PS_WX_SUN + '</g>' + PS_WX_CLOUD);
  }
  if (['rainy', 'pouring', 'lightning-rainy', 'snowy-rainy', 'hail'].includes(condition)) {
    return svg('<g transform="translate(0 -3)">' + PS_WX_CLOUD + '</g>' + PS_WX_RAIN);
  }
  return svg(PS_WX_CLOUD);
}
// Number(null) is 0; a missing forecast field must stay missing.
const psWxNum = v => (v === null || v === undefined || v === '' || typeof v === 'boolean' ? NaN : Number(v));
const psWxDeg = v => (Number.isFinite(v) ? `${Math.round(v)}°` : '—');
function psWxDate(v) {
  const d = v ? new Date(v) : null;
  return d && !Number.isNaN(d.getTime()) ? d : null;
}

function psWxDay(hass, now) {
  try {
  const parts = new Intl.DateTimeFormat('en-CA', {timeZone: hass?.config?.time_zone || 'UTC', year:'numeric', month:'2-digit', day:'2-digit'}).formatToParts(new Date(now));
  const get = key => parts.find(p => p.type === key)?.value;
  return `${get('year')}-${get('month')}-${get('day')}`;
  } catch (_) { return null; }
}
function psWxTime(hass, value) {
  const date = psWxDate(value);
  return date ? new Intl.DateTimeFormat(hass?.locale?.language || 'en-GB', {
    timeZone: hass?.config?.time_zone || 'UTC', hour: '2-digit', minute: '2-digit', hour12: hass?.locale?.time_format === '12',
  }).format(date) : '—';
}

// Dawn-to-dusk band with the sun's path between sunrise and sunset.
function psWxArc(hass, w, now) {
  const dawn = psWxDate(w.dawn), dusk = psWxDate(w.dusk);
  const rise = psWxDate(w.sunrise) || dawn, set = psWxDate(w.sunset) || dusk;
  if (!dawn || !dusk || !(dusk > dawn) || !(set > rise)) return '';
  const W = 308, base = 64, pad = 50 * 60_000, x0 = +dawn - pad, x1 = +dusk + pad;
  const X = t => 6 + (t - x0) / (x1 - x0) * (W - 12);
  const Y = t => base - Math.max(0, Math.sin(Math.PI * (t - rise) / (set - rise))) * 48;
  let path = '';
  for (let t = +rise; t <= +set; t += 10 * 60_000) path += `${path ? 'L' : 'M'}${X(t).toFixed(1)},${Y(t).toFixed(1)}`;
  path += `L${X(+set).toFixed(1)},${Y(+set).toFixed(1)}`;
  const n = Math.min(Math.max(now, x0), x1);
  const up = now >= +rise && now <= +set;
  const band = (a, b, fill, extra = '') => `<rect x="${X(a).toFixed(1)}" y="${base - 2}" width="${Math.max(0, X(b) - X(a)).toFixed(1)}" height="4" fill="${fill}"${extra}/>`;
  return `<svg class="wx-arc" viewBox="0 0 ${W} 96" role="img" aria-label="Daylight from ${psEsc(psWxTime(hass, dawn))} to ${psEsc(psWxTime(hass, dusk))}">
    ${band(x0, +dawn, 'var(--border-hi)')}${band(+dawn, +rise, 'var(--twilight)')}${band(+rise, +set, 'var(--yellow)', ' opacity=".85"')}${band(+set, +dusk, 'var(--twilight)')}${band(+dusk, x1, 'var(--border-hi)')}
    <path d="${path}Z" fill="var(--yellow)" opacity=".12"/>
    <path d="${path}" fill="none" stroke="var(--yellow)" stroke-width="1.6"/>
    <line x1="${X(n).toFixed(1)}" x2="${X(n).toFixed(1)}" y1="${up ? (Y(now) + 6).toFixed(1) : 14}" y2="${base}" stroke="var(--fg)" stroke-width="1" stroke-dasharray="2 3" opacity=".55"/>
    ${up ? `<circle cx="${X(now).toFixed(1)}" cy="${Y(now).toFixed(1)}" r="6" fill="var(--yellow)" stroke="var(--pop)" stroke-width="2"/>` : ''}
    <text x="6" y="${base + 15}">dawn ${psEsc(psWxTime(hass, dawn))}</text>
    <text x="${W - 6}" y="${base + 15}" text-anchor="end">dusk ${psEsc(psWxTime(hass, dusk))}</text>
    ${w.sunrise && w.sunset ? `<text x="${W / 2}" y="${base + 28}" text-anchor="middle">sunrise ${psEsc(psWxTime(hass, rise))} · sunset ${psEsc(psWxTime(hass, set))}</text>` : ''}
    <text class="strong" x="${X(n).toFixed(1)}" y="10" text-anchor="${n > (x0 + x1) / 2 ? 'end' : 'start'}">now ${psEsc(psWxTime(hass, new Date(now)))}</text>
  </svg>`;
}

// Chip plus popover for the Right now card. Empty when the payload has
// nothing to show (no weather entity and no location for the sun).
function psWeatherChip(hass, w, open, now = Date.now()) {
  if (!w || w.success !== true || w.date !== psWxDay(hass, now)) return '';
  const temp = psWxNum(w.temperature), high = psWxNum(w.high), low = psWxNum(w.low);
  const daylight = psWxNum(w.daylight_minutes);
  const hasHL = Number.isFinite(high) || Number.isFinite(low);
  if (!Number.isFinite(temp) && !hasHL && !Number.isFinite(daylight)) return '';
  const rise = psWxDate(w.sunrise), set = psWxDate(w.sunset);
  const night = rise && set ? now < +rise || now > +set : false;
  const cond = PS_WX_LABEL[w.condition] || (w.condition ? String(w.condition).replace(/[-_]/g, ' ') : '');
  const dur = m => `${Math.floor(m / 60)}<small>h</small> ${m % 60}<small>m</small>`;
  const chipMain = Number.isFinite(temp) ? psWxDeg(temp)
    : Number.isFinite(daylight) ? `${Math.floor(daylight / 60)} h ${daylight % 60} m` : psWxDeg(high);
  const chipSub = hasHL ? `H <b>${psWxDeg(high)}</b> L <b>${psWxDeg(low)}</b>`
    : Number.isFinite(temp) ? '' : 'daylight';
  const chipLabel = [cond, Number.isFinite(temp) ? `now ${psWxDeg(temp)}` : '',
    hasHL ? `high ${psWxDeg(high)}, low ${psWxDeg(low)}` : ''].filter(Boolean).join(', ') || 'Today’s weather';

  const hours = Array.isArray(w.cloud_cover_hours) ? w.cloud_cover_hours.filter(h => Number.isFinite(psWxNum(h?.cloud)) && psWxDate(h?.time)) : [];
  const avg = psWxNum(w.cloud_cover_avg);
  const hasCloud = Number.isFinite(avg) && hours.length > 0;
  const from = psWxDate(w.cloud_cover_from);
  const cloudSub = !hasCloud ? 'Not in forecast'
    : w.cloud_cover_complete ? 'Dawn to dusk avg' : `Partial avg from ${psWxTime(hass, from)}`;
  const firstHour = +psWxDate(w.dawn || hours[0]?.time);
  const lastHour = +psWxDate(w.dusk || hours[hours.length - 1]?.time);
  const chartStart = w.cloud_cover_start ? +psWxDate(w.cloud_cover_start) : Math.floor(firstHour / 3600000) * 3600000;
  const chartSpan = Math.max(3600000, (w.cloud_cover_end ? +psWxDate(w.cloud_cover_end) : Math.floor(lastHour / 3600000) * 3600000 + 3600000) - chartStart);
  let peak = null;
  for (const h of hours) if (!peak || Number(h.cloud) > Number(peak.cloud)) peak = h;
  const clouds = hasCloud ? `
    <div class="wx-sec">
      <div class="h"><span>Cloud by hour</span><span>Peak <b class="num">${Math.round(peak.cloud)}%</b> at <b class="num">${psEsc(psWxTime(hass, peak.time))}</b></span></div>
      <div class="wx-clouds" style="position:relative" aria-hidden="true">${hours.map(h => `<span class="${now >= +psWxDate(h.time) && now < +psWxDate(h.time) + 3600000 ? 'now' : ''}" style="position:absolute;bottom:0;left:${(+psWxDate(h.time)-chartStart)/chartSpan*100}%;width:${3600000/chartSpan*100}%;height:${Math.max(4, Math.min(100, Number(h.cloud)))}%"></span>`).join('')}</div>
      <div class="wx-clouds-x"><span>${psEsc(psWxTime(hass, new Date(chartStart).toISOString()))}</span><span>${psEsc(psWxTime(hass, new Date(chartStart + chartSpan / 2).toISOString()))}</span><span>${psEsc(psWxTime(hass, new Date(chartStart + chartSpan).toISOString()))}</span></div>
    </div>` : '';
  const day = (() => {
    try {
      return new Date(`${w.date}T12:00:00`).toLocaleDateString(hass?.locale?.language || undefined, { weekday: 'short', day: 'numeric', month: 'short' });
    } catch (_) { return ''; }
  })();
  const fetched = psWxDate(w.fetched_at);
  const source = w.source ? `From <code>${psEsc(w.source)}</code>` : '';
  const location = typeof w.display_location === 'string' ? w.display_location.trim() : '';

  return `<div class="wx">
    <button type="button" class="wx-chip" data-wx="toggle" aria-haspopup="dialog" aria-expanded="${open}" aria-controls="ps-wx-pop" aria-label="${psEsc(chipLabel)}">
      ${psWxIcon(w.condition, night)}<span class="num">${chipMain}</span>${chipSub ? `<span class="hl num">${chipSub}</span>` : ''}
    </button>
    <div class="wx-pop" id="ps-wx-pop" role="dialog" aria-label="Today’s weather"${open ? '' : ' hidden'}>
      <div class="wx-head">
        <div>
          <div class="day">Today${day ? ` · ${psEsc(day)}` : ''}</div>
          <div class="cond">${psEsc(cond || 'No weather forecast')}</div>
          ${location ? `<div class="wx-location">${psEsc(location)}</div>` : ''}
        </div>
        <button type="button" class="wx-close" data-wx="close" aria-label="Close">×</button>
      </div>
      <div class="wx-stats">
        <div class="wx-stat${hasHL ? '' : ' miss'}"><span class="k">High / low (${psEsc(w.temperature_unit || '°C')})</span>
          <span class="v num">${hasHL ? `<span class="hi">${psWxDeg(high)}</span><span class="sep">/</span><span class="lo">${psWxDeg(low)}</span>` : '—'}</span>
          <span class="s">${hasHL ? (w.high_low_source !== 'daily' ? 'Available hourly forecast' : Number.isFinite(temp) ? `Now ${psWxDeg(temp)}` : 'Forecast') : 'Needs a weather entity'}</span></div>
        <div class="wx-stat${hasCloud ? '' : ' miss'}"><span class="k">Cloud cover</span>
          <span class="v num">${hasCloud ? `${Math.round(avg)}<small>%</small>` : '—'}</span>
          <span class="s">${psEsc(cloudSub)}</span></div>
        <div class="wx-stat${Number.isFinite(daylight) ? '' : ' miss'}"><span class="k">Daylight</span>
          <span class="v num">${Number.isFinite(daylight) ? dur(Math.round(daylight)) : '—'}</span>
          <span class="s">Dawn to dusk</span></div>
      </div>
      ${w.forecast_stale ? '<p class="hint">Forecast refresh unavailable. Retained forecast values may be out of date.</p>' : ''}
      ${clouds}
      ${Number.isFinite(daylight) ? `<div class="wx-sec">${psWxArc(hass, w, now)}</div>` : ''}
      ${source || fetched ? `<div class="wx-foot"><span>${source}</span>${fetched ? `<span>Updated ${psEsc(psWxTime(hass, fetched))}</span>` : ''}</div>` : ''}
    </div>
  </div>`;
}

// Cars for the Right now tiles, from the same canonical loadpoint snapshot as
// the Energy flow scene: at most two, plugged in at home or drawing power.
// A car with several loadpoint rows (charger and vehicle telemetry) is one tile.
function psShownCars(snapshot) {
  const rows = Array.isArray(snapshot?.loadpoints) ? snapshot.loadpoints : [];
  const groups = new Map();
  for (const row of rows) {
    if (!row || typeof row !== 'object') continue;
    const id = String(row.vin || row.vehicle_id || row.loadpoint_id || '').trim().toLowerCase();
    if (!id) continue;
    if (!groups.has(id)) groups.set(id, []);
    groups.get(id).push(row);
  }
  const cars = [];
  for (const [id, list] of [...groups].sort(([a], [b]) => a.localeCompare(b))) {
    if (list.some(r => r.connected === false || (r.site_presence && String(r.site_presence).trim().toLowerCase() !== 'home'))) continue;
    const connected = list.filter(r => r.connected === true)
      .sort((a, b) => String(a.loadpoint_id || '').localeCompare(String(b.loadpoint_id || '')));
    const row = connected[0] || list[0];
    const kw = typeof row.current_power_kw === 'number' && Number.isFinite(row.current_power_kw)
      && !['unknown', 'commanded'].includes(row.confidence) ? row.current_power_kw : NaN;
    const charging = typeof row.actual_charging === 'boolean' ? row.actual_charging : (row.is_charging === true || row.status === 'charging');
    if (!connected.length && !(Math.abs(kw) > 0.05) && !charging) continue;
    const soc = typeof row.soc === 'number' && row.soc >= 0 && row.soc <= 100 ? ` · ${Math.round(row.soc)}%` : '';
    const state = !Number.isFinite(kw) ? (connected.length ? 'Plugged in · power not reported' : 'Power not reported')
      : charging || kw > 0.05 ? 'Charging' : kw < -0.05 ? 'Powering the home' : 'Plugged in';
    cars.push({ id, name: String(row.vehicle_name || 'EV').trim() || 'EV', kw, sub: `${state}${soc}` });
  }
  return cars.slice(0, 2);
}

class PsNowCard extends PsCardBase {
  constructor() {
    super();
    this._wxOpen = false;
    this.addEventListener('click', e => this._onWxClick(e));
    this.addEventListener('click', e => this._onTileClick(e));
    this._wxOutside = e => {
      if (!this._wxOpen) return;
      const wx = this.querySelector?.('.wx');
      if (wx && (e.composedPath?.() || []).includes(wx)) return;
      this._setWx(false);
    };
    this._wxKey = e => {
      if (this._wxOpen && e.key === 'Escape') { this._setWx(false); this.querySelector?.('.wx-chip')?.focus(); }
    };
  }

  connectedCallback() {
    super.connectedCallback();
    window.addEventListener?.('click', this._wxOutside, true);
    window.addEventListener?.('keydown', this._wxKey);
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    window.removeEventListener?.('click', this._wxOutside, true);
    window.removeEventListener?.('keydown', this._wxKey);
  }

  _onTileClick(e) {
    const btn = e.target?.closest?.('[data-detail], [data-goto]');
    if (!btn) return;
    if (btn.dataset.detail) this._signal('ps-detail-open', { metric: btn.dataset.detail, entities: this.ents, opener: btn });
    else this._signal('ps-goto', { key: btn.dataset.goto });
  }

  _onWxClick(e) {
    const btn = e.target?.closest?.('[data-wx]');
    if (!btn) return;
    const open = btn.dataset.wx === 'toggle' ? !this._wxOpen : false;
    this._setWx(open);
    if (open) this.querySelector?.('.wx-close')?.focus();
    else if (btn.dataset.wx === 'close') this.querySelector?.('.wx-chip')?.focus();
  }

  // Toggle in place so opening never waits for a re-render.
  _setWx(open) {
    this._wxOpen = open;
    const pop = this.querySelector?.('.wx-pop');
    if (pop) pop.hidden = !open;
    this.querySelector?.('.wx-chip')?.setAttribute('aria-expanded', String(open));
  }

  _signature() {
    const data = psApiPeek('power_sync/optimization');
    const wx = psApiPeek(PS_WX_PATH);
    const cars = psShownCars(psApiPeek('power_sync/ev/loadpoints/status')).map(c => `${c.name}:${c.kw}:${c.sub}`).join(',');
    return `${super._signature()}#${cars}|${data?.last_optimization || ''}|${data?.current_action || ''}|${data?.planned_current_action || ''}|${data?.next_action_time || ''}|${this._hass?.config?.time_zone}|${Math.floor(Date.now() / 60000)}|${wx?.fetched_at || ''}`;
  }

  _render() {
    const hass = this._hass, en = this.ents;
    const data = this._api('power_sync/optimization');
    const soc = psNum(hass, en.soc);
    const homeLoad = psHomeLoad(hass, en.home);
    const solar = psKw(hass, en.solar), home = homeLoad.kw;
    const battery = psKw(hass, en.battery), grid = psKw(hass, en.grid);
    const imp = psMinor(hass, en.importPrice);
    const exp = psLiveExportRate(hass, en, Date.now());
    const unit = psMinorUnit(hass);
    const modeState = psState(hass, en.mode);
    const mode = modeState?.state || 'normal';
    const control = psBatteryControl(modeState);
    const remaining = Number(modeState?.attributes?.remaining_minutes);
    const monitoring = data ? !!data.monitoring_mode : psState(hass, en.monitoring)?.state === 'on';
    const enabled = data ? !!data.enabled : psState(hass, en.optimizer)?.state === 'on';
    const { rows } = psSchedule(data);
    const now = Date.now();

    // Mode pill
    let pill = '', modeText = '';
    if (mode !== 'normal' && mode !== 'unknown' && mode !== 'unavailable') {
      pill = `<span class="pill ${control?.pill || 'override'}">${psEsc(control?.label || 'Battery control active')}</span>`;
      modeText = Number.isFinite(remaining) ? `Current command: ${psDuration(remaining)} remaining` : 'Current battery command';
    } else if (monitoring) {
      pill = '<span class="pill mon">Monitoring only</span>';
      modeText = 'The optimiser plans but doesn’t send battery commands';
    } else if (enabled) {
      pill = '<span class="pill on">Optimiser on</span>';
      modeText = 'The optimiser is controlling the battery';
    } else if (data || en.optimizer) {
      pill = '<span class="pill off">Optimiser off</span>';
      modeText = 'The battery follows its own settings';
    }

    const commandStatus = modeState?.attributes?.command_status;
    const restoring = commandStatus === 'restore_pending';
    const starting = commandStatus === 'pending';
    if (restoring) modeText = 'Waiting for restoration to finish';
    else if (starting) modeText = 'Waiting for command acknowledgement';

    // Headline
    // In monitoring mode nothing is executed, so the effective action is only
    // the safe default. Describe the battery from its power instead and put the
    // plan's intent (planned_current_action) in the lead.
    const actKey = monitoring ? '' : psActionKey(data?.effective_current_action || data?.current_action);
    const plannedKey = monitoring ? psActionKey(data?.planned_current_action || data?.current_action) : actKey;
    const { interval } = psSchedule(data);
    const runEnd = monitoring ? null : psPlannedRunEnd(rows, interval, actKey, now);
    // Self-consumption allows solar charging as well as supplying the home.
    // Describe the measured flow rather than treating this control as discharge.
    const solarHome = Number.isFinite(solar) && Number.isFinite(home) && home > 0.1 && solar >= home && Number.isFinite(grid) && Math.abs(grid) <= 0.1;
    const gridExporting = Number.isFinite(grid) && grid < -0.1;
    const selfHeadline = !Number.isFinite(battery) ? 'Self-consumption is enabled.'
      : battery < -0.1 ? (solarHome ? 'Solar is powering the home and charging the battery.' : 'The battery is charging.')
      : battery > 0.1 && gridExporting ? 'The battery is discharging and the site is exporting.'
      : battery > 0.1 ? 'The battery is powering the home.'
      : solarHome ? 'Solar is powering the home.' : 'The battery is idle.';
    // A planned charge without an active battery command is only intent: the
    // Powerwall can discharge or rest instead, as during a Tesla calibration
    // (observed 2026-11-30). Describe the measured flow and flag the plan.
    const chargeNotFollowed = actKey === 'charge' && !restoring && !starting && !PS_MODE_TEXT[mode]
      && Number.isFinite(battery) && battery >= -0.1;
    // The same holds for a planned export: before the discharge command is
    // active, or after it ends, the battery can charge from solar instead
    // (ticket #21, 2026-12-02). Exporting needs battery discharge and, when
    // grid power is known, measured site export.
    const exportNotFollowed = actKey === 'export' && !restoring && !starting && !PS_MODE_TEXT[mode]
      && Number.isFinite(battery) && (battery <= 0.1 || (Number.isFinite(grid) && !gridExporting));
    let headline;
    if (restoring) headline = 'Restoring normal operation…';
    else if (starting) headline = mode === 'force_charge' ? 'Starting charge…' : 'Starting discharge…';
    else if (mode === 'force_charge' || mode === 'force_discharge') headline = control.message;
    else if (mode === 'hold_soc') headline = `Holding the battery at ${psFix(soc, 0)}%.`;
    else if (mode === 'self_consumption') headline = selfHeadline;
    else if (chargeNotFollowed || exportNotFollowed) headline = selfHeadline;
    else if (actKey === 'charge') headline = `Charging${imp <= 0.05 ? ' on free power' : solar > Math.max(0.2, -battery) ? ' from solar' : ''}.`;
    else if (actKey === 'export') headline = 'Exporting to the grid.';
    else if (actKey === 'hold') headline = `Holding the battery at ${psFix(soc, 0)}%.`;
    else if (actKey === 'self') headline = selfHeadline;
    else headline = Number.isFinite(battery) ? selfHeadline : 'Live battery power is unavailable.';

    // Lead: next step and the plan's low point in the next 24 hours.
    const parts = [];
    const planDriven = !restoring && !starting && !PS_MODE_TEXT[mode];
    if (chargeNotFollowed) parts.push('The plan is to charge now, but the battery is not charging.');
    else if (exportNotFollowed) parts.push('The plan is to export now, but the battery is not exporting.');
    else if (planDriven && runEnd && runEnd - now >= 20 * 60_000) {
      parts.push(`The plan keeps ${actKey === 'self' ? 'self-consumption' : 'this going'} until <span class="num">${psEsc(psWhen(hass, runEnd))}</span>.`);
    }
    if (planDriven && monitoring && plannedKey) parts.push(`The plan would ${PS_ACT[plannedKey][0].toLowerCase()} now.`);
    const nextChange = psNextChange(data, plannedKey, now);
    if (nextChange) {
      parts.push(`Next it ${monitoring ? 'would' : 'will'} ${PS_ACT[nextChange.key][0].toLowerCase()} at <span class="num">${psEsc(psWhen(hass, nextChange.t))}</span>.`);
    }
    const day = rows.filter(r => r.t >= now && r.t <= now + 24 * 3_600_000 && Number.isFinite(r.soc));
    let low = null;
    if (day.length) {
      low = day.reduce((a, b) => (b.soc < a.soc ? b : a));
      if (Number.isFinite(soc) && low.soc < soc - 1) {
        parts.push(`The plan takes the battery down to <span class="num">${Math.round(low.soc)}%</span> at <span class="num">${psEsc(psWhen(hass, low.t))}</span>.`);
      }
    }
    const lead = parts.join(' ');

    // Gauge
    const floor = psPercent(data?.reserve_visibility?.active_software_floor_percent ?? data?.reserve_recommendation?.recommended_percent);
    const left = psKwh(hass, en.energyLeft), cap = psKwh(hass, en.capacity);
    const backup = psNum(hass, en.backup);
    const socPct = Number.isFinite(soc) ? Math.max(0, Math.min(100, soc)) : 0;
    const rateWord = !Number.isFinite(battery) || Math.abs(battery) < 0.05 ? 'Idle' : battery < 0 ? 'Charging' : 'Discharging';
    const gauge = Number.isFinite(soc) ? `
      <div class="gauge" aria-label="Battery ${Math.round(soc)} percent">
        <div class="cell" aria-hidden="true">
          ${low ? `<div class="low" style="height:${Math.max(0, Math.min(100, low.soc))}%"></div>` : ''}
          <div class="fill" style="height:${socPct}%"></div>
          ${Number.isFinite(floor) && floor > 0 ? `<div class="res" style="bottom:${Math.min(100, floor)}%"></div>` : ''}
        </div>
        <div class="gauge-read">
          <div class="soc num">${Math.round(soc)}<small>%</small></div>
          <span>${rateWord}${rateWord === 'Idle' ? '' : ` <b class="num">${psKwText(battery)}</b>`}</span>
          ${Number.isFinite(left) && Number.isFinite(cap) && cap > 0 ? `<span><b class="num">${psFix(left)}</b> of <b class="num">${psFix(cap)} kWh</b></span>` : ''}
          ${Number.isFinite(floor) && floor > 0 ? `<span>Export floor <b class="num">${Math.round(floor)}%</b></span>` : ''}
          ${Number.isFinite(backup) && backup > 0 ? `<span>About <b class="num">${backup >= 10 ? Math.round(backup) : psFix(backup)} h</b> of backup</span>` : ''}
        </div>
      </div>` : '';

    // Readouts. Each one opens its detail (history and totals), as on mobile;
    // a car opens the Car charging card.
    const read = (label, color, kw, sub, idle, target) => {
      const zero = !Number.isFinite(kw) || Math.abs(kw) < 0.05;
      const value = Number.isFinite(kw) ? Math.abs(kw).toFixed(1) : '—';
      const attr = target.metric ? `data-detail="${target.metric}"` : `data-goto="${target.card}"`;
      const action = target.metric ? `Show ${label.toLowerCase()} history` : 'Show car charging';
      return `<button type="button" class="read ${zero && idle ? 'zero' : ''}${!zero ? ' active' : ''}" style="--c:var(${color})" ${attr} aria-label="${psEsc(`${label} ${value} kilowatts, ${sub}. ${action}`)}"><span class="k"><span class="lbl">${psEsc(label)}</span><span class="chev" aria-hidden="true">›</span></span><span class="v num">${value}<small>kW</small></span><span class="s">${psEsc(sub)}</span></button>`;
    };
    const cars = psShownCars(this._api('power_sync/ev/loadpoints/status'));
    const carKw = homeLoad.mayIncludeEv ? 0 : cars.reduce((sum, car) => sum + Math.max(0, Number.isFinite(car.kw) ? car.kw : 0), 0);
    const dailySolar = psKwh(hass, en.dailySolar);
    const solarSub = Number.isFinite(solar) && solar >= 0.05 ? 'Generating'
      : Number.isFinite(dailySolar) ? (dailySolar < 0.05 ? 'Nothing generated today' : `${psFix(dailySolar)} kWh today`) : 'Not generating';
    const battSub = !Number.isFinite(battery) || Math.abs(battery) < 0.05 ? 'Idle' : battery < 0 ? 'Charging' : 'Discharging';
    const gridSub = !Number.isFinite(grid) || Math.abs(grid) < 0.05 ? 'Idle'
      : grid > 0 ? `Importing${Number.isFinite(imp) ? ` at ${imp.toFixed(1)} ${unit}/kWh` : ''}`
        : `Exporting${Number.isFinite(exp.minor) ? ` at ${exp.minor.toFixed(1)} ${exp.unit}/kWh` : ''}${exp.qualifier}`;
    const pos = v => (Number.isFinite(v) && v > 0.05 ? v : 0);
    const from = [['--yellow', pos(solar)], ['--green', pos(battery)], ['--cyan', pos(grid)]];
    const to = [['--purple', pos(home)], ['--blue', pos(carKw)], ['--green', pos(-battery)], ['--red', pos(-grid)]];
    const bar = list => list.filter(([, v]) => v > 0).map(([c, v]) => `<span style="--c:var(${c});flex:${v.toFixed(2)}"></span>`).join('');
    const cachedWx = psApiPeek(PS_WX_PATH);
    const wxDay = psWxDay(hass, now);
    const refreshDay = cachedWx?.date && cachedWx.date !== wxDay && this._wxRequestedDate !== wxDay && !psApiCache.get(PS_WX_PATH)?.promise;
    if (refreshDay) this._wxRequestedDate = wxDay;
    const wxChip = this._config.weather === false ? ''
      : psWeatherChip(hass, this._api(PS_WX_PATH, cachedWx?.forecast_stale ? 60000 : PS_WX_TTL_MS, refreshDay), this._wxOpen, now);

    this.innerHTML = `
      <div class="now-grid">
        <div>
          ${pill || wxChip ? `<div class="now-top">${pill ? `<div class="mode">${pill}<span>${psEsc(modeText)}</span></div>` : ''}${wxChip}</div>` : ''}
          <h1>${psEsc(headline)}</h1>
          ${lead ? `<p class="lead">${lead}</p>` : ''}
        </div>
        ${gauge}
      </div>
      <div class="power">
        ${en.solar ? read('Solar', '--yellow', solar, solarSub, true, { metric: 'solar' }) : ''}
        ${en.home ? read('Home', '--purple', home, 'Using', false, { metric: 'home' }) : ''}
        ${en.battery ? read('Battery', '--green', battery, battSub, true, { metric: 'battery' }) : ''}
        ${en.grid ? read('Grid', grid < -0.05 ? '--red' : '--cyan', grid, gridSub, true, { metric: 'grid' }) : ''}
        ${cars.map(car => read(car.name, '--blue', car.kw, car.sub, true, { card: 'ev' })).join('')}
        <div class="balance" aria-hidden="true">
          <span>From</span><div class="bar">${bar(from)}</div>
          <span>To</span><div class="bar">${bar(to)}</div>
        </div>
      </div>`;
  }
}

// ─── Right now: detail ───────────────────────────────────────────
// Opened from a Right now tile, as the mobile app's detail screen: the live
// value, a day of power or a rolling period of energy, totals and related
// cards. Day power comes from the recorder; energy from calendar history.
// Dates are Home Assistant dates (its time zone), as calendar history uses.

const PS_DETAIL = {
  solar: { title: 'Solar', up: '--yellow', upName: 'Solar' },
  home: { title: 'Home', up: '--purple', upName: 'Home' },
  grid: { title: 'Grid', up: '--cyan', down: '--red', upName: 'Import', downName: 'Export' },
  battery: { title: 'Battery', up: '--purple', down: '--green', upName: 'Discharge', downName: 'Charge' },
};
const PS_DETAIL_PERIODS = [['day', 'Day'], ['week', 'Week'], ['month', 'Month'], ['year', 'Year']];
const PS_DETAIL_LINKS = {
  solar: [['sl48', 'Solar and load forecast', 'The next 48 hours']],
  home: [['sl48', 'Solar and load forecast', 'What the home is expected to use']],
  grid: [['tariff', 'Tariff today', 'Your prices and tariff periods']],
  battery: [['health', 'Battery health', 'Capacity and degradation'], ['packs', 'Battery packs', 'Each pack’s charge and status']],
};
// Retry a failed or incomplete history read after this long.
const PS_DETAIL_RETRY_MS = 60_000;

const psPad2 = n => String(n).padStart(2, '0');
// Wall-clock parts of `t` in `tz` (the browser's zone when unset or invalid).
function psZoneParts(t, tz) {
  try {
    const parts = new Intl.DateTimeFormat('en-CA', {
      timeZone: tz || undefined, hourCycle: 'h23', year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', second: '2-digit',
    }).formatToParts(new Date(t));
    const p = Object.fromEntries(parts.map(x => [x.type, x.value]));
    return { y: +p.year, m: +p.month, d: +p.day, h: +p.hour % 24, mi: +p.minute, s: +p.second };
  } catch (_) {
    const d = new Date(t);
    return { y: d.getFullYear(), m: d.getMonth() + 1, d: d.getDate(), h: d.getHours(), mi: d.getMinutes(), s: d.getSeconds() };
  }
}
// The YYYY-MM-DD date of `t` in `tz`.
function psZoneDate(t, tz) {
  const p = psZoneParts(t, tz);
  return `${p.y}-${psPad2(p.m)}-${psPad2(p.d)}`;
}
// Epoch ms of midnight starting `date` in `tz`, across DST changes.
function psZoneMidnight(date, tz) {
  const [y, m, d] = String(date).split('-').map(Number);
  const want = Date.UTC(y, m - 1, d);
  let t = want;
  for (let i = 0; i < 3; i++) {
    const p = psZoneParts(t, tz);
    const diff = want - Date.UTC(p.y, p.m - 1, p.d, p.h, p.mi, p.s);
    if (!diff) break;
    t += diff;
  }
  return t;
}
// Calendar arithmetic on YYYY-MM-DD strings, independent of any time zone.
function psDateUtc(date) {
  const [y, m, d] = String(date).split('-').map(Number);
  return new Date(Date.UTC(y, m - 1, d));
}
function psUtcDate(dt) {
  return `${dt.getUTCFullYear()}-${psPad2(dt.getUTCMonth() + 1)}-${psPad2(dt.getUTCDate())}`;
}
// The date `steps` periods away. Months clamp, so 31 March less a month is 28 February.
function psShiftDate(date, period, steps) {
  const dt = psDateUtc(date), day = dt.getUTCDate();
  if (period === 'day') dt.setUTCDate(day + steps);
  else if (period === 'week') dt.setUTCDate(day + 7 * steps);
  else {
    dt.setUTCDate(1);
    if (period === 'month') dt.setUTCMonth(dt.getUTCMonth() + steps); else dt.setUTCFullYear(dt.getUTCFullYear() + steps);
    dt.setUTCDate(Math.min(day, new Date(Date.UTC(dt.getUTCFullYear(), dt.getUTCMonth() + 1, 0)).getUTCDate()));
  }
  return psUtcDate(dt);
}
// Calendar history answers a week with the Monday-to-Sunday week holding the
// end date and a month with its calendar month, each cut at that date. A
// rolling week or month can need the period before as well.
function psRollingRange(date, period) {
  const end = psDateUtc(date);
  if (period === 'week') {
    const ends = [date];
    const sinceMonday = (end.getUTCDay() + 6) % 7;
    if (sinceMonday < 6) ends.unshift(psShiftDate(date, 'day', -sinceMonday - 1));
    return { ends, from: psShiftDate(date, 'day', -6) };
  }
  if (period === 'month') {
    const from = psShiftDate(psShiftDate(date, 'month', -1), 'day', 1);
    const ends = [date];
    if (from.slice(0, 7) !== date.slice(0, 7)) ends.unshift(psUtcDate(new Date(Date.UTC(end.getUTCFullYear(), end.getUTCMonth(), 0))));
    return { ends, from };
  }
  return { ends: [date], from: `${end.getUTCFullYear()}-01-01` };
}
// Calendar history rows are Wh.
function psEnergyBucket(row) {
  const t = Date.parse(String(row?.timestamp ?? ''));
  if (!Number.isFinite(t)) return null;
  const kwh = key => { const v = Number(row[key]); return Number.isFinite(v) ? v / 1000 : 0; };
  return {
    t, solar: kwh('solar_generation'), home: kwh('home_consumption'),
    gridImport: kwh('grid_import'), gridExport: kwh('grid_export'),
    batteryCharge: kwh('battery_charge'), batteryDischarge: kwh('battery_discharge'),
  };
}
function psSumBuckets(list) {
  if (!list.length) return null;
  const keys = ['solar', 'home', 'gridImport', 'gridExport', 'batteryCharge', 'batteryDischarge'];
  const out = { t: list[0].t };
  for (const k of keys) out[k] = list.reduce((a, b) => a + (b[k] || 0), 0);
  return out;
}
// One bar per Home Assistant day (week, month) or month (year).
function psGroupBuckets(list, period, tz) {
  const groups = new Map();
  for (const b of list) {
    const day = psZoneDate(b.t, tz);
    const k = period === 'year' ? day.slice(0, 7) : day;
    if (!groups.has(k)) groups.set(k, []);
    groups.get(k).push(b);
  }
  return [...groups].sort((a, b) => a[0].localeCompare(b[0]))
    .map(([k, g]) => ({ ...psSumBuckets(g), t: g[0].t, label: k.length === 7 ? `${k}-01` : k }));
}
// Up and down energy for one bucket: import/export, discharge/charge.
function psMetricKwh(b, metric) {
  if (metric === 'solar') return { up: b.solar, down: 0 };
  if (metric === 'home') return { up: b.home, down: 0 };
  if (metric === 'grid') return { up: b.gridImport, down: b.gridExport };
  return { up: b.batteryDischarge, down: b.batteryCharge };
}
function psMetricEntity(en, metric) {
  return { solar: en.solar, home: en.home, grid: en.grid, battery: en.battery }[metric];
}
// Recorder rows are state changes. Each value holds until the next change
// (the last until `stop`), so integrate durations: 5-minute time-weighted
// points for the chart, and kWh above and below zero.
function psIntegratePower(rows, s0, s1, stop, scale = 1) {
  const bucketMs = 5 * 60_000, n = Math.max(1, Math.ceil((s1 - s0) / bucketMs));
  const sum = new Array(n).fill(0), dur = new Array(n).fill(0);
  const pts = rows.map(row => {
    const t = Date.parse(row.last_changed || (row.lu ? row.lu * 1000 : '') || row.last_updated);
    const raw = row.state ?? row.s;
    const v = raw === null || raw === undefined || raw === '' ? NaN : Number(raw) * scale;
    return [t, v];
  }).filter(([t]) => Number.isFinite(t)).sort((a, b) => a[0] - b[0]);
  let upKwh = 0, downKwh = 0;
  const end = Math.min(s1, stop);
  for (let i = 0; i < pts.length; i++) {
    const [t, v] = pts[i];
    const a = Math.max(t, s0), b = Math.min(i + 1 < pts.length ? pts[i + 1][0] : end, end);
    if (!(b > a) || !Number.isFinite(v)) continue;
    const kwh = v * (b - a) / 3_600_000;
    if (kwh > 0) upKwh += kwh; else downKwh -= kwh;
    for (let x = a; x < b;) {
      const k = Math.min(n - 1, Math.floor((x - s0) / bucketMs));
      const edge = Math.min(b, s0 + (k + 1) * bucketMs);
      sum[k] += v * (edge - x); dur[k] += edge - x;
      x = edge > x ? edge : b;
    }
  }
  const points = [];
  for (let k = 0; k < n; k++) if (dur[k] > 0) points.push([(k * bucketMs) / 3_600_000, sum[k] / dur[k]]);
  return { points, upKwh, downKwh };
}

// A solar string's power in kW. Powerwall string sensors report it as an
// attribute from a periodic scan, ignored once the scan is old.
const PS_STRING_SCAN_MAX_MS = 15 * 60_000;
function psStringKw(hass, id) {
  if (!psAvailable(hass, id)) return NaN;
  const attrs = psState(hass, id).attributes || {};
  if (psIsPowerSensor(hass, id)) return psKw(hass, id);
  const scanned = Date.parse(attrs.last_scan);
  if (attrs.power_w == null || Date.now() - scanned > PS_STRING_SCAN_MAX_MS) return NaN;
  return Number(attrs.power_w) / 1000;
}
function psIsPowerSensor(hass, id) {
  return ['w', 'kw', 'mw'].includes(String(psState(hass, id)?.attributes?.unit_of_measurement || '').toLowerCase());
}
function psStringLabel(hass, id) {
  const attrs = psState(hass, id)?.attributes || {};
  if (attrs.string_label) return `String ${attrs.string_label}`;
  const pv = /pv_?(?:power_)?(\d)(?!\d)/i.exec(id);
  return pv ? `PV${pv[1]}` : attrs.friendly_name || id;
}

class PsDetailDialog extends PsCardBase {
  open({ hass, metric, entities, opener, cards }) {
    this._metric = metric;
    this._config = { entities: entities || {} };
    this._opener = opener;
    this._owner = opener?.closest?.('ps-now-card, ps-today-card, ps-energy-card') || null;
    this._cards = new Set(cards || []);
    this._hass = hass;
    this._period = 'day';
    this._date = this._today();
    this._hist = null;
    this._histSig = '';
    this._rev = 0;
    const cfg = PS_DETAIL[metric];
    this.innerHTML = `<dialog class="settings-dialog detail-dialog" aria-labelledby="detail-title"><header><h2 id="detail-title">${psEsc(cfg.title)}</h2><button type="button" class="btn quiet" data-close aria-label="Close ${psEsc(cfg.title.toLowerCase())} details">×</button></header><div data-now></div><div data-hist></div><div data-links></div></dialog>`;
    const dialog = this.querySelector('dialog');
    this._dialog = dialog;
    dialog.addEventListener('click', e => this._onClick(e));
    dialog.addEventListener('keydown', e => {
      if (e.key !== 'Tab') return;
      const controls = [...dialog.querySelectorAll('button:not(:disabled), svg[tabindex]')];
      const active = dialog.getRootNode().activeElement;
      if (!controls.length) { e.preventDefault(); return; }
      if (e.shiftKey && active === controls[0]) { e.preventDefault(); controls.at(-1).focus(); }
      else if (!e.shiftKey && active === controls.at(-1)) { e.preventDefault(); controls[0].focus(); }
    });
    dialog.addEventListener('close', () => {
      const goto = this._goto;
      if (goto) this._signal('ps-goto', { key: goto });
      this._ro?.disconnect();
      const focusTarget = this._opener?.isConnected ? this._opener : this._owner?.querySelector?.(`[data-detail="${metric}"]`);
      this.remove();
      if (!goto) focusTarget?.focus?.();
    });
    this._renderLinks();
    dialog.showModal();
    if ('ResizeObserver' in window) {
      let lastWidth = 0;
      this._ro = new ResizeObserver(entries => {
        const w = Math.round(entries[0]?.contentRect?.width || 0);
        if (w && w !== lastWidth) { lastWidth = w; this._draw(); }
      });
      this._ro.observe(dialog);
    }
    this.hass = hass;
  }

  get _tz() { return this._hass?.config?.time_zone || undefined; }
  _today() { return psZoneDate(Date.now(), this._tz); }

  _onClick(e) {
    const btn = e.target?.closest?.('button');
    if (!btn || btn.disabled) return;
    if (btn.hasAttribute('data-close')) { this._dialog.close(); return; }
    if (btn.dataset.link) { this._goto = btn.dataset.link; this._dialog.close(); return; }
    const today = this._today();
    if (btn.dataset.period) {
      this._period = btn.dataset.period;
      this._date = today;
    } else if (btn.dataset.step) {
      const next = psShiftDate(this._date, this._period, Number(btn.dataset.step));
      this._date = next > today ? today : next;
    } else return;
    this._refocus = btn.dataset.period ? `[data-period="${btn.dataset.period}"]` : `[data-step="${btn.dataset.step}"]`;
    this._invalidate();
  }

  _signature() {
    const data = psApiPeek('power_sync/optimization');
    // The minute keeps an open dialog checking whether its history is due a refresh.
    return `${super._signature()}#${this._period}|${this._date}|${this._hist?.rev || 0}|${data?.last_optimization || ''}|${Math.floor(Date.now() / 60000)}`;
  }

  _renderLinks() {
    const rows = (PS_DETAIL_LINKS[this._metric] || []).filter(([key]) => this._cards.has(key));
    this.querySelector('[data-links]').innerHTML = rows.length
      ? `<div class="links">${rows.map(([key, label, sub]) => `<button type="button" class="link" data-link="${key}"><span>${psEsc(label)}<small>${psEsc(sub)}</small></span><span aria-hidden="true">›</span></button>`).join('')}</div>`
      : '';
  }

  _render() {
    const nowEl = this.querySelector('[data-now]'), histEl = this.querySelector('[data-hist]');
    if (!nowEl || !histEl) return;
    nowEl.innerHTML = this._nowHtml();
    const key = `${this._period}|${this._date}`;
    const hist = this._hist?.key === key ? this._hist : null;
    // Load a new selection; refresh today's history once its cache expires
    // and retry a failed or incomplete read, keeping the last result shown.
    const due = hist && hist.refreshAt && Date.now() >= hist.refreshAt;
    if ((!hist || due) && this._loading !== key) this._load(key, !!hist?.retry);
    const sig = `${key}|${hist ? hist.rev : 'loading'}`;
    if (sig === this._histSig) return;
    this._histSig = sig;
    const active = this.getRootNode?.()?.activeElement;
    const restore = this._refocus || (active && histEl.contains(active)
      ? (active.dataset.period ? `[data-period="${active.dataset.period}"]` : active.dataset.step ? `[data-step="${active.dataset.step}"]` : null) : null);
    this._refocus = null;
    histEl.innerHTML = this._histHtml(hist);
    if (restore) histEl.querySelector(restore)?.focus();
  }

  _nowHtml() {
    const hass = this._hass, en = this.ents, m = this._metric, cfg = PS_DETAIL[m];
    const stat = (k, v, unit, sub, color) => `<div class="stat"><span class="k">${psEsc(k)}</span><span class="v"${color ? ` style="color:var(${color})"` : ''}>${v}${unit ? `<small>${psEsc(unit)}</small>` : ''}</span>${sub ? `<span class="s">${psEsc(sub)}</span>` : ''}</div>`;
    const kw = m === 'home' ? psHomeLoad(hass, en.home).kw : psKw(hass, psMetricEntity(en, m));
    const idle = !Number.isFinite(kw) || Math.abs(kw) < 0.05;
    const sub = m === 'solar' ? (idle ? 'Not generating' : 'Generating')
      : m === 'home' ? 'Using now'
        : m === 'grid' ? (idle ? 'Idle' : kw > 0 ? 'Importing' : 'Exporting')
          : (idle ? 'Idle' : kw > 0 ? 'Discharging' : 'Charging');
    const color = m === 'battery' ? '--green' : m === 'grid' && kw < -0.05 ? cfg.down : cfg.up;
    const stats = [stat('Now', Number.isFinite(kw) ? Math.abs(kw).toFixed(1) : '—', 'kW', sub, color)];
    if (m === 'battery') {
      const soc = psNum(hass, en.soc);
      if (Number.isFinite(soc)) {
        const left = psKwh(hass, en.energyLeft), cap = psKwh(hass, en.capacity);
        stats.push(stat('Charge', Math.round(soc), '%', Number.isFinite(left) && Number.isFinite(cap) && cap > 0 ? `${psFix(left)} of ${psFix(cap)} kWh` : '', '--green'));
      }
    }
    if (m === 'grid') {
      const imp = psMinor(hass, en.importPrice), exp = psLiveExportRate(hass, en, Date.now());
      if (Number.isFinite(imp)) stats.push(stat('Import price', imp.toFixed(1), `${psMinorUnit(hass)}/kWh`, Number.isFinite(exp.minor) ? `Export ${exp.minor.toFixed(1)} ${exp.unit}/kWh${exp.qualifier}` : ''));
    }
    if (m === 'solar') {
      const daily = psKwh(hass, en.dailySolar);
      if (Number.isFinite(daily)) stats.push(stat('Today', psFix(daily), 'kWh', 'Generated so far', '--yellow'));
      const fs = psForecastSeries(psApiPeek('power_sync/optimization'));
      if (fs) {
        const now = Date.now(), today = this._today();
        const midnight = psZoneMidnight(psShiftDate(today, 'day', 1), this._tz), next = psZoneMidnight(psShiftDate(today, 'day', 2), this._tz);
        let rest = 0, tomorrow = 0, peak = 0, any = false;
        fs.solar.forEach((v, i) => {
          if (!Number.isFinite(v) || !Number.isFinite(fs.t[i])) return;
          const kwh = v * fs.interval / 60;
          if (fs.t[i] >= now && fs.t[i] < midnight) { rest += kwh; any = true; }
          else if (fs.t[i] >= midnight && fs.t[i] < next) { tomorrow += kwh; peak = Math.max(peak, v); any = true; }
        });
        if (any) {
          stats.push(stat('Forecast, rest of today', psFix(rest), 'kWh', '', '--yellow'));
          if (tomorrow > 0 || peak > 0) stats.push(stat('Forecast, tomorrow', psFix(tomorrow), 'kWh', `Peak ${psFix(peak)} kW`, '--yellow'));
        }
      }
    }
    return `<div class="stat-grid">${stats.join('')}</div>${this._stringsHtml()}`;
  }

  // Power from each solar string. Inverters list inputs with nothing connected,
  // so a string shows once it has generated (now, or in the loaded day).
  _stringsHtml() {
    if (this._metric !== 'solar') return '';
    const hass = this._hass, day = this._hist?.strings || {};
    this._stringsSeen ||= new Set();
    for (const id of this.ents.strings || []) {
      if (psStringKw(hass, id) > 0.025 || day[id] > 0.05) this._stringsSeen.add(id);
    }
    const rows = (this.ents.strings || []).filter(id => this._stringsSeen.has(id)).map(id => {
      const kw = psStringKw(hass, id);
      return `<dt>${psEsc(psStringLabel(hass, id))}</dt><dd>${Number.isFinite(kw) ? `${kw.toFixed(2)} kW` : '—'}</dd>`;
    });
    return rows.length ? `<section style="margin-top:14px"><h3><span>Solar strings</span><span class="meta">Now</span></h3><dl class="kv">${rows.join('')}</dl></section>` : '';
  }

  // A calendar date (YYYY-MM-DD) in the user's language.
  _dateText(date, opts) {
    return psDateUtc(date).toLocaleDateString(this._hass?.locale?.language || undefined, { ...opts, timeZone: 'UTC' });
  }

  _histHtml(hist) {
    const m = this._metric, cfg = PS_DETAIL[m], period = this._period, date = this._date;
    const today = this._today();
    const label = period === 'day' ? (date === today ? 'Today' : this._dateText(date, { weekday: 'short', day: 'numeric', month: 'short' }))
      : period === 'year' ? date.slice(0, 4)
        : `${period === 'week' ? 'Week' : 'Month'} to ${this._dateText(date, { day: 'numeric', month: 'short' })}`;
    const seg = `<div class="seg" style="--n:4" role="group" aria-label="History period">${PS_DETAIL_PERIODS.map(([p, text]) => `<button type="button" data-period="${p}" aria-pressed="${p === period}">${text}</button>`).join('')}</div>`;
    const dates = `<div class="date-row"><button type="button" data-step="-1" aria-label="Earlier">‹</button><b>${psEsc(label)}</b><button type="button" data-step="1" aria-label="Later"${date >= today ? ' disabled' : ''}>›</button></div>`;
    let chart, totals = '';
    if (!hist) chart = '<p class="empty">Loading history…</p>';
    else if (hist.error) chart = `<p class="empty">${psEsc(hist.error)}</p>`;
    else {
      const legend = m === 'grid' ? (period === 'day' ? 'Import above the line, export below.' : 'Imported above the line, exported below.')
        : m === 'battery' ? (period === 'day' ? 'Discharge above the line, charge below.' : 'Discharged above the line, charged below.') : '';
      const partial = hist.partial ? '<div class="callout amber"><b>Some of this period is missing</b><span>Part of the history couldn’t be loaded, so these totals are incomplete. PowerSync will try again shortly.</span></div>'
        : hist.limited ? `<div class="callout amber"><b>History is limited</b><span>${psEsc(hist.limited)} These totals may be incomplete.</span></div>` : '';
      chart = `<svg class="chart" role="img" aria-label="${psEsc(`${cfg.title} ${period === 'day' ? 'power' : 'energy'}, ${label}`)}"></svg>${legend ? `<p class="hint">${legend}</p>` : ''}${partial}`;
      const t = hist.totals;
      if (t) {
        const k = v => `${psFix(v)} kWh`;
        const rows = m === 'solar' ? [['Generated', k(t.solar)]] : m === 'home' ? [['Used', k(t.home)]]
          : m === 'grid' ? [['Imported', k(t.gridImport)], ['Exported', k(t.gridExport), 'ok'], ['Net', k(t.gridImport - t.gridExport)]]
            : [['Charged', k(t.batteryCharge)], ['Discharged', k(t.batteryDischarge)]];
        if (period === 'day' && (m === 'solar' || m === 'home') && Number.isFinite(hist.peak)) rows.push(['Peak', `${psFix(hist.peak)} kW`]);
        for (const [id, kwh] of Object.entries(hist.strings || {})) if (kwh > 0.05) rows.push([`${psStringLabel(this._hass, id)} generated`, k(kwh)]);
        totals = `<section><h3><span>Totals${hist.partial || hist.limited ? ' (incomplete)' : ''}</span><span class="meta">${psEsc(label)}</span></h3><dl class="kv">${rows.map(([a, b, c]) => `<dt>${psEsc(a)}</dt><dd${c ? ` class="${c}"` : ''}>${psEsc(b)}</dd>`).join('')}</dl></section>`;
      }
    }
    return `${seg}${dates}<section><h3><span>${period === 'day' ? 'Power' : 'Energy'}</span><span class="meta">${period === 'day' ? 'kW' : 'kWh'}</span></h3>${chart}</section>${totals}`;
  }

  async _load(key, force = false) {
    this._loading = key;
    const [period, date] = key.split('|');
    let result;
    try {
      result = await this._fetch(period, date, force);
    } catch (err) {
      result = { error: 'History is unavailable right now.' };
    }
    if (this._loading !== key) return;
    this._loading = null;
    const now = Date.now();
    const retry = !!(result.error || result.partial);
    const refreshAt = retry ? now + PS_DETAIL_RETRY_MS : date >= this._today() ? now + PS_HISTORY_TTL_MS : 0;
    this._hist = { key, rev: ++this._rev, retry, refreshAt, ...result };
    clearTimeout(this._refreshTimer);
    if (refreshAt) this._refreshTimer = setTimeout(() => this._invalidate(), refreshAt - now + 50);
    this._invalidate();
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    clearTimeout(this._refreshTimer);
  }

  async _calendar(period, end, ttl, force) {
    const path = `power_sync/calendar_history?period=${period}&end_date=${end}`;
    let r = await psApi(this._hass, path, ttl, force);
    // Slow recorder or Tesla history keeps loading after the response; ask once more.
    if (r?.success === false && r?.reason === 'loading') {
      await new Promise(resolve => setTimeout(resolve, 2500));
      r = await psApi(this._hass, path, ttl, true);
    }
    if (!r || r.success === false || !Array.isArray(r.time_series)) return null;
    // Without long-term statistics the API can answer with today's row only.
    return { rows: r.time_series.map(psEnergyBucket).filter(Boolean), limited: r.history_limited === true, message: r.history_message || '' };
  }

  async _fetch(period, date, force = false) {
    const tz = this._tz;
    const ttl = date >= this._today() ? PS_HISTORY_TTL_MS : 3_600_000;
    if (period === 'day') {
      const [power, day, strings] = await Promise.all([this._dayPower(date, ttl, force), this._calendar('day', date, ttl, force), this._dayStrings(date, ttl, force)]);
      // Limited calendar history may hold only part of the day; the recorder covers it all.
      const calendar = day && !(day.limited && power.totals) ? psSumBuckets(day.rows) : null;
      const totals = calendar || power.totals;
      if (!power.up.length && !totals) return { error: power.failed || !day ? 'History is unavailable right now.' : 'No history for this day.' };
      // Totals without the chart (or the reverse) still show; retry the missing half.
      const limited = calendar && day.limited ? (day.message || 'Home Assistant has no long-term statistics for this day.') : '';
      return { ...power, totals, partial: !!power.failed, limited, strings };
    }
    const { ends, from } = psRollingRange(date, period);
    const parts = await Promise.all(ends.map(end => this._calendar(period, end, ttl, force)));
    const failed = parts.filter(p => !p).length;
    if (failed === parts.length) return { error: 'History is unavailable right now.' };
    const limited = parts.find(p => p?.limited);
    const limitedText = limited ? (limited.message || 'Home Assistant has no long-term statistics for part of this period.') : '';
    const rows = parts.flatMap(p => p?.rows || []).filter(b => { const day = psZoneDate(b.t, tz); return day >= from && day <= date; });
    const buckets = psGroupBuckets(rows, period, tz);
    if (!buckets.length) return failed ? { error: 'History is unavailable right now.' } : { error: limitedText || 'No history for this period.' };
    return { buckets, totals: psSumBuckets(buckets), partial: failed > 0, limited: limitedText };
  }

  // Each solar string's kWh for the day, by entity. Best effort: a failed read
  // leaves the strings out and does not affect the rest of the day.
  async _dayStrings(date, ttl, force) {
    const ids = this._metric === 'solar' ? (this.ents.strings || []).filter(id => psIsPowerSensor(this._hass, id)) : [];
    if (!ids.length) return {};
    const tz = this._tz, s0 = psZoneMidnight(date, tz), s1 = psZoneMidnight(psShiftDate(date, 'day', 1), tz);
    const raw = await psApi(this._hass, `history/period/${new Date(s0).toISOString()}?end_time=${new Date(s1).toISOString()}&filter_entity_id=${ids.join(',')}&minimal_response&no_attributes`, ttl, force);
    const out = {};
    for (const id of ids) {
      const series = Array.isArray(raw) && raw.find(s => s?.[0]?.entity_id === id);
      if (!series) continue;
      const unit = String(psState(this._hass, id).attributes.unit_of_measurement).toLowerCase();
      out[id] = psIntegratePower(series, s0, s1, Date.now(), unit === 'w' ? 0.001 : unit === 'mw' ? 1000 : 1).upKwh;
    }
    return out;
  }

  // A day of the metric's power in Home Assistant's day, as 5-minute points.
  async _dayPower(date, ttl, force) {
    const m = this._metric, id = psMetricEntity(this.ents, m), tz = this._tz;
    const s0 = psZoneMidnight(date, tz), s1 = psZoneMidnight(psShiftDate(date, 'day', 1), tz);
    const empty = { up: [], down: [], peak: NaN, totals: null, start: s0, hours: (s1 - s0) / 3_600_000 };
    if (!id) return empty;
    const raw = await psApi(this._hass, `history/period/${new Date(s0).toISOString()}?end_time=${new Date(s1).toISOString()}&filter_entity_id=${id}&minimal_response&no_attributes`, ttl, force);
    if (!Array.isArray(raw)) return { ...empty, failed: true };
    const series = raw.find(s => Array.isArray(s) && s.length);
    if (!series) return empty;
    const unit = String(psState(this._hass, id)?.attributes?.unit_of_measurement || '').toLowerCase();
    const scale = unit === 'w' ? 0.001 : unit === 'mw' ? 1000 : 1;
    const { points, upKwh, downKwh } = psIntegratePower(series, s0, s1, Date.now(), scale);
    const up = points.map(([h, v]) => [h, Math.max(0, v)]), down = points.map(([h, v]) => [h, Math.min(0, v)]);
    // Totals when calendar history has none.
    const totals = { t: s0, solar: 0, home: 0, gridImport: 0, gridExport: 0, batteryCharge: 0, batteryDischarge: 0 };
    if (m === 'solar') totals.solar = upKwh;
    else if (m === 'home') totals.home = upKwh;
    else if (m === 'grid') { totals.gridImport = upKwh; totals.gridExport = downKwh; }
    else { totals.batteryDischarge = upKwh; totals.batteryCharge = downKwh; }
    return { ...empty, up, down, peak: up.length ? Math.max(...up.map(p => p[1])) : NaN, totals: points.length ? totals : null };
  }

  _draw() {
    const svg = this.querySelector('svg.chart');
    const hist = this._hist;
    if (!svg || !hist || hist.error || hist.key !== `${this._period}|${this._date}`) return;
    // Live state updates re-run _draw; redrawing would hide an open tooltip.
    const drawn = `${hist.rev}|${svg.clientWidth}`;
    if (svg === this._drawnSvg && drawn === this._drawnSig) return;
    this._drawnSvg = svg; this._drawnSig = drawn;
    const m = this._metric, cfg = PS_DETAIL[m], hass = this._hass, two = !!cfg.down;
    const lang = hass?.locale?.language || undefined;
    if (this._period === 'day') {
      const at = h => new Date(hist.start + h * 3_600_000);
      const upMax = psNiceMax(hist.up.map(p => p[1]), 1);
      const downMax = two ? psNiceMax(hist.down.map(p => -p[1]), 0) : 0;
      const y0 = two && downMax > 0 ? -downMax : 0;
      const series = [{ name: cfg.upName, pts: hist.up, c: cfg.up, fill: cfg.up, fillOp: 0.15 }];
      if (two) series.push({ name: cfg.downName, pts: hist.down, c: cfg.down, fill: cfg.down, fillOp: 0.15, abs: true });
      psChart(svg, {
        x0: 0, x1: hist.hours || 24, y0, y1: upMax, yTicks: psTicks(y0, upMax, 4), yFmt: v => Math.abs(v),
        xFmt: h => psWxTime(hass, at(h)), tooltipTime: h => psWxTime(hass, at(h)), series,
      });
      return;
    }
    const year = this._period === 'year';
    const vals = hist.buckets.map(b => psMetricKwh(b, m));
    const up = vals.map(v => v.up), down = two ? vals.map(v => v.down) : null;
    const y1 = psNiceMax(up, 1), dMax = two ? psNiceMax(down, 0) : 0;
    const y0 = two && dMax > 0 ? -dMax : 0;
    const text = (date, opts) => psDateUtc(date).toLocaleDateString(lang, { ...opts, timeZone: 'UTC' });
    const short = year ? { month: 'short' } : this._period === 'week' ? { weekday: 'short' } : { day: 'numeric' };
    psBars(svg, {
      vals: up, down, y0, y1, yTicks: psTicks(y0, y1, 4), yFmt: v => Math.abs(v), pos: cfg.up, neg: cfg.down || cfg.up,
      names: [cfg.upName, cfg.downName], unit: 'kWh',
      times: hist.buckets.map(b => text(b.label, year ? { month: 'long', year: 'numeric' } : { weekday: 'short', day: 'numeric', month: 'short' })),
      labels: hist.buckets.map((b, i) => [i + 0.5, text(b.label, short)]),
    });
  }
}

function psOpenDetail(root, hass, detail, cards) {
  if (!PS_DETAIL[detail?.metric] || root.querySelector('ps-detail-dialog')) return null;
  const dialog = document.createElement('ps-detail-dialog');
  // Keep the modal outside movable cards so responsive reflow preserves it.
  root.appendChild(dialog);
  dialog.open({ hass, metric: detail.metric, entities: detail.entities, opener: detail.opener, cards });
  return dialog;
}

// Curtailment status. Read only; drawn without any HACS frontend card.
function psCurtailmentRows(hass, en) {
  const rows = [];
  const dc = psState(hass, en.dc);
  if (dc) {
    const unavailable = ['unknown', 'unavailable'].includes(dc.state);
    const active = dc.state === 'Active';
    const confirmed = dc.attributes?.effect_confirmed === true;
    rows.push({
      name: 'Solar export',
      text: active ? (confirmed ? 'Curtailed' : 'Curtailment requested')
        : dc.state === 'Pending' ? 'Pending' : unavailable ? 'Unavailable' : 'Normal',
      hint: active
        ? (confirmed ? 'Measured export is below the threshold.' : 'The command was accepted. Measured export has not confirmed it yet.')
        : dc.state === 'Pending' ? 'Export is not confirmed as stopped yet.' : '',
      cls: active || dc.state === 'Pending' ? 'warn' : unavailable ? '' : 'ok',
    });
  }
  const ac = psState(hass, en.inverter);
  if (ac) {
    const raw = String(ac.state);
    const a = ac.attributes || {};
    const limit = Number(a.power_limit_percent ?? NaN);
    const bad = ['unknown', 'unavailable', 'offline', 'error', 'disabled', 'not configured'].includes(raw.toLowerCase());
    rows.push({
      name: 'AC inverter',
      text: ['unknown', 'unavailable'].includes(raw) ? 'Unavailable' : raw,
      hint: a.ac_power_complete === false ? 'Telemetry incomplete.' : '',
      cls: bad ? '' : raw === 'Normal' ? 'ok' : 'warn',
    });
    if (!bad && Number.isFinite(limit)) rows.push({ name: 'AC inverter power limit', text: `${limit}%`, hint: '', cls: '' });
  }
  return rows;
}

class PsCurtailmentCard extends PsCardBase {
  _render() {
    const rows = psCurtailmentRows(this._hass, this.ents);
    if (!rows.length) {
      this.innerHTML = '<p class="empty">Waiting for data.</p>';
      return;
    }
    this.innerHTML = `<dl class="kv">${rows.map(r => `<dt>${psEsc(r.name)}</dt><dd class="txt ${r.cls}">${psEsc(r.text)}</dd>`).join('')}</dl>${
      rows.filter(r => r.hint).map(r => `<p class="hint">${psEsc(r.name)}: ${psEsc(r.hint)}</p>`).join('')}`;
  }
}

// Manual AC inverter controls use the same services as the classic dashboard.
// Keep them native so they remain available without a HACS button-card.
class PsInverterControlsCard extends PsCardBase {
  constructor() {
    super();
    this.addEventListener('click', e => this._onClick(e));
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    clearTimeout(this._confirmTimer);
    this._confirm = null;
  }

  _available() {
    const state = psState(this._hass, this.ents.inverter)?.state?.toLowerCase();
    return !!state && !['unknown', 'unavailable', 'offline', 'error'].includes(state);
  }

  _render() {
    const state = psState(this._hass, this.ents.inverter);
    const available = this._available();
    if (!available) this._confirm = null;
    const buttons = [['load_following', 'Load Follow', 'amber'], ['shutdown', 'Stop', 'danger'], ['restore', 'Restore', 'quiet']];
    this.innerHTML = `
      <div class="row2"><span class="lab">Inverter status</span><span>${psEsc(state?.state || 'Unavailable')}</span></div>
      <div class="actions">${buttons.map(([action, label, cls]) => `<button type="button" class="btn ${cls}${action === 'restore' ? ' full' : ''}" data-inverter-action="${action}" ${!available || this._busy ? 'disabled' : ''}>${this._busy === action ? 'Sending…' : this._confirm === action ? `Confirm ${label.toLowerCase()}` : label}</button>`).join('')}</div>
      <p class="hint">Load Follow limits solar to home load or zero export, depending on the inverter. Stop requests zero output; Restore returns normal operation. Tap twice to confirm.</p>`;
  }

  async _onClick(e) {
    const button = e.target.closest('button[data-inverter-action]');
    const action = button?.dataset.inverterAction;
    if (!button || button.disabled || this._busy || !this._available()
      || !['load_following', 'shutdown', 'restore'].includes(action)) return;
    clearTimeout(this._confirmTimer);
    if (this._confirm !== action) {
      this._confirm = action;
      this._confirmTimer = setTimeout(() => { this._confirm = null; this._render(); }, PS_CONFIRM_MS);
      this._render();
      return;
    }
    this._confirm = null;
    this._busy = action;
    this._render();
    try {
      const ok = await this._call('power_sync', action === 'restore' ? 'restore_inverter' : 'curtail_inverter',
        action === 'restore' ? {} : { mode: action });
      if (ok) this._toast('Request sent. Check inverter status and measured solar power for the result.');
    } finally {
      this._busy = null;
      this._render();
    }
  }
}

// ─── Battery controls ────────────────────────────────────────────

const PS_DURATIONS = [5, 15, 30, 60, 120, 240];
// Long one-off presets (up to 12 hours) for every timed battery control.
const PS_LONG_DURATIONS = [480, 720];
const PS_CONTROL_KINDS = {
  charge: { service: 'force_charge', label: 'Charge', done: 'Charging' },
  discharge: { service: 'force_discharge', label: 'Discharge', done: 'Discharging' },
  self: { service: 'set_self_consumption', label: 'Power the home', done: 'Powering the home' },
  hold: { service: 'hold_battery_soc', label: 'Hold charge', done: 'Holding charge' },
};
const PS_MODE_TEXT = {
  force_charge: ['Charging', 'Charge requested.'],
  force_discharge: ['Discharging', 'Discharge requested.'],
  self_consumption: ['Powering the home', 'The battery is powering the home.'],
  hold_soc: ['Holding charge', 'Holding the battery at its current charge.'],
};

function psUntilPreview(value, timeZone, now = Date.now()) {
  if (!/^(?:[01][0-9]|2[0-3]):[0-5][0-9]$/.test(value)) return { error: 'Enter a finish time in HH:mm format.' };
  if (!timeZone) return { error: 'Home Assistant timezone is unavailable.' };
  try {
    const clock = new Intl.DateTimeFormat('en-GB', { timeZone, hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
    const day = new Intl.DateTimeFormat('en-CA', { timeZone, year: 'numeric', month: '2-digit', day: '2-digit' });
    for (let at = (Math.floor(now / 60000) + 1) * 60000; at <= now + 48 * 3600000; at += 60000) {
      if (clock.format(at) !== value) continue;
      const minutes = Math.ceil((at - now) / 60000);
      if (minutes > 1440) return { error: 'The next occurrence exceeds the 24-hour maximum. Choose a shorter window.' };
      const tomorrow = day.format(at) !== day.format(now);
      return { minutes, label: `until ${value}${tomorrow ? ' tomorrow' : ' today'} (${timeZone}; about ${psDuration(minutes)})` };
    }
  } catch (_) { return { error: 'Home Assistant timezone is unavailable.' }; }
  return { error: 'No upcoming finish time is available.' };
}

/** Advanced controls have independent drafts and never send legacy Force. */
class PsAdvancedBatteryControls extends HTMLElement {
  _siteLimitReasonText(code) {
    const messages = {
      configuration_unavailable: 'Fresh gateway configuration unavailable. Retry the read.',
      pairing_changed: 'Pairing changed. Confirm the new gateway before changing limits.',
      battery_system_unsupported: 'Native site limits require a Tesla Powerwall.',
      control_site_unavailable: 'The Powerwall control site is unavailable.',
      local_gateway_unconfigured: 'A paired local Powerwall gateway with a valid address is required.',
      monitoring_handoff_active: 'The Monitoring Mode handoff is still in progress.',
      generation_replaced: 'The integration was reloaded. Refresh control state.',
      monitoring_only_profile: 'The selected battery connection is monitoring only and does not permit writes.',
      settings_pending: 'A Powerwall settings change is unresolved. In Developer tools > Actions, run PowerSync: Recover Powerwall local settings under supervision, then try again.',
      foreign_site_owner: 'Another PowerSync entry has an active control or recovery obligation for this site.',
      force_charge_active: 'A force-charge control is active. Site limits remain blocked until it finishes.',
      force_discharge_active: 'A force-discharge control is active. Site limits remain blocked until it finishes.',
      hold_soc_active: 'A Hold charge control is active. Site limits remain blocked until it finishes.',
      self_consumption_active: 'A Power the home control is active. Site limits remain blocked until it finishes.',
      dispatch_stopping: 'A local battery dispatch is stopping.',
      settings_recovering: 'Powerwall settings recovery is in progress.',
      control_method_changing: 'The battery control method is changing.',
      native_max_startup_pending: 'Full-rate charging startup recovery is pending.',
      local_recovery_pending: 'Local Powerwall dispatch recovery is pending.',
      optimizer_restore_pending: 'A previous optimizer force control still needs to be restored.',
      backup_preparation_active: 'Backup preparation is active.',
      backup_recovery_unavailable: 'Backup preparation recovery is unresolved.',
      battery_dispatch_pending: 'A local battery dispatch still has a pending release or recovery.',
      native_max_charge_pending: 'Full-rate charging still has a pending release or recovery.',
    };
    return Object.hasOwn(messages, code) ? messages[code] : '';
  }
  _siteLimitBlockMessage(capabilities) {
    return this._siteLimitReasonText(capabilities.block_reason)
      || (capabilities.readable === false ? this._siteLimitReasonText('configuration_unavailable') : '')
      || 'Site-limit writes are unavailable. Refresh control state; if this persists, share the control status with support.';
  }
  constructor() {
    super();
    this._contextGeneration = 0; this._readSerial = 0;
    this._errors = {}; this._loading = new Set();
    this._draft = this._newDraft();
    this._busy = false;
    this.addEventListener('input', e => {
      const key = e.target.dataset?.advancedField;
      if (key) { e.stopPropagation(); this._confirm = null; this._draft[key] = e.target.type === 'checkbox' ? e.target.checked : e.target.value; if (key === 'mode') { this._draft.power_w = String(Math.abs(Number(this._draft.power_w)) || 1800); this._draft.target_soc = this._draft.mode === 'charge' ? '80' : this._draft.mode === 'discharge' ? '40' : ''; this._render(); } }
    });
    this.addEventListener('click', e => {
      const action = e.target.closest('[data-advanced-action]')?.dataset.advancedAction;
      if (action) { e.stopPropagation(); void this._act(action); }
    });
  }
  set hass(hass) { this._hass = hass; if (!this.innerHTML) this._render(); this._loadInitial(); }
  connectedCallback() { this._loadInitial(); }
  _loadInitial() {
    if (!this.isConnected || !this._hass?.callApi || this._initialRead === this._contextGeneration) return;
    this._initialRead = this._contextGeneration; void this._refresh();
  }
  set controlMode(value) {
    if (this._controlMode === value) return;
    this._controlMode = value;
    if (this.isConnected && this._initialRead === this._contextGeneration) void this._refresh();
  }
  _newDraft() { return { power_w: '1800', minutes: '30', import_limit_w: '', export_limit_w: '', clear_import_limit: false, clear_export_limit: false, mode: 'power', target_soc: '', backup_minutes: '120', takeover: false }; }
  _restoreTargetDraft(output, entryId) {
    const userId = this._hass?.user?.id;
    const siteId = output.entry_id ?? entryId;
    const capability = output.capabilities?.battery_output;
    if (!userId || !siteId || !capability?.supported) return;
    const key = `${PS_BATTERY_TARGET_KEY}:${JSON.stringify([userId, siteId])}`;
    if (this._targetStorageKey === key) return;
    this._targetStorageKey = key;
    if (this._confirm === 'target') this._confirm = null;

    const { mode, power_w, minutes, target_soc, takeover } = this._newDraft();
    Object.assign(this._draft, { mode, power_w, minutes, target_soc, takeover });
    const saved = psStore(key, null);
    if (!saved || !['power', 'up_to', 'idle', 'charge', 'discharge'].includes(saved.mode)) return;
    if (!Number.isInteger(saved.minutes) || saved.minutes < 1 || saved.minutes > 1440) return;
    if (!Number.isInteger(saved.power_w) || Math.abs(saved.power_w) > 10000) return;
    if (saved.power_w === 0 && !capability.zero_hold_supported) return;
    if (saved.target_soc !== undefined && (!capability.target_soc_supported || saved.power_w === 0 ||
        !Number.isInteger(saved.target_soc) || saved.target_soc < 1 || saved.target_soc > 100)) return;
    if ((saved.mode === 'idle' && saved.power_w !== 0) ||
        (saved.mode === 'charge' && (saved.power_w >= 0 || saved.target_soc === undefined)) ||
        (saved.mode === 'discharge' && (saved.power_w <= 0 || saved.target_soc === undefined)) ||
        (saved.mode === 'up_to' && (saved.power_w <= 0 || !capability.up_to_supported))) return;
    Object.assign(this._draft, {
      mode: saved.mode,
      power_w: saved.mode === 'idle' ? power_w : String(saved.mode === 'power' ? saved.power_w : Math.abs(saved.power_w)),
      minutes: String(saved.minutes),
      target_soc: saved.target_soc === undefined ? '' : String(saved.target_soc),
    });
  }
  set entryId(value) {
    if (value === this._entryId) return;
    this._entryId = value; ++this._contextGeneration;
    this._targetStorageKey = null;
    this._draft = this._newDraft(); this._output = null; this._limits = null; this._backup = null;
    this._confirm = null; this._busy = false; this._message = ''; this._errors = {}; this._loading = new Set(); this._render(); this._loadInitial();
  }
  _path(resource, entryId = this._entryId) { return `power_sync/powerwall/${resource}${entryId ? `?entry_id=${encodeURIComponent(entryId)}` : ''}`; }
  async _refresh(generation = this._contextGeneration) {
    const entryId = this._entryId, serial = ++this._readSerial;
    const resources = [['battery_dispatch', '_output'], ['native_site_limits', '_limits'], ['backup_preparation', '_backup']];
    const current = () => generation === this._contextGeneration && serial === this._readSerial;
    this._loading = new Set(resources.map(([path]) => path)); this._render();
    await Promise.all(resources.map(async ([path, field]) => {
      try {
        const value = await this._hass.callApi('GET', this._path(path, entryId));
        if (!current()) return;
        if (value?.success === false || value?.schema_version !== 1) throw Error(value?.error || 'Unsupported control status. Update the backend.');
        if (path === 'battery_dispatch') this._restoreTargetDraft(value, entryId);
        this[field] = value; delete this._errors[path];
      } catch (error) {
        if (current()) this._errors[path] = psApiErrorText(error) || 'Status unavailable';
      } finally {
        if (current()) { this._loading.delete(path); this._render(); }
      }
    }));
  }
  async _act(action) {
    if (this._busy) return;
    const generation = this._contextGeneration, isCurrent = () => generation === this._contextGeneration;
    if (action === 'refresh') {
      this._busy = true; this._render();
      try { await this._refresh(generation); } finally { if (isCurrent()) { this._busy = false; this._render(); } }
      return;
    }
    this._messageAction = action;
    const d = this._draft, output = this._output, limits = this._limits;
    let resource, body;
    const integer = (s, signed = false) => (signed ? /^-?[0-9]+$/ : /^[0-9]+$/).test(s.trim()) ? Number(s.trim()) : NaN;
    try {
      if (action === 'target') {
        const magnitude = integer(d.power_w, d.mode === 'power'), power = d.mode === 'idle' ? 0 : d.mode === 'charge' ? -magnitude : magnitude, seconds = integer(d.minutes) * 60;
        if (this._errors.battery_dispatch || !output?.capabilities?.battery_output?.supported || !Number.isInteger(power) || (power === 0 && !output.capabilities.battery_output.zero_hold_supported) || Math.abs(power) > Math.min(10000, output.capabilities.battery_output.max_power_w ?? 10000) || !Number.isInteger(seconds) || seconds < 60 || seconds > 86400) throw Error('Enter battery watts within ±10000 W and 1–1440 whole minutes.');
        resource = 'battery_dispatch'; body = { power_w: power, duration_seconds: seconds, expected_control_revision: output.control_revision, takeover: d.takeover };
        if ((d.mode === 'charge' || d.mode === 'discharge') && d.target_soc === '') throw Error('Enter the target battery level.');
        if (d.target_soc !== '') {
          const target = integer(d.target_soc);
          if (!output.capabilities.battery_output.target_soc_supported || power === 0 || !Number.isInteger(target) || target < 1 || target > 100) throw Error('Use a target from 1 to 100% with nonzero battery watts.');
          body.target_soc = target;
        }
        if (d.mode === 'up_to') {
          if (!output.capabilities.battery_output.up_to_supported || power <= 0) throw Error('Enter the maximum discharge power in whole watts above zero.');
          body.output_mode = 'up_to';
        }
      } else if (action.startsWith('backup_')) {
        resource = 'backup_preparation'; body = {};
        if (action === 'backup_start') {
          const minutes = integer(d.backup_minutes);
          if (!this._backup?.capabilities.writable || !Number.isInteger(minutes) || minutes < 1 || minutes > 1440) throw Error('Use a backup duration from 1 to 1440 whole minutes.');
          body.duration_minutes = minutes;
        } else if (action === 'backup_cancel') {
          if (!this._backup?.operation?.can_cancel) throw Error('Refresh the owned backup window first.');
          Object.assign(body, { operation: 'cancel', operation_id: this._backup.operation.operation_id });
        } else body.operation = 'reconcile';
      } else if (action === 'stop') {
        if (!output?.operation?.active) throw Error('Refresh the active battery target first.');
        resource = 'battery_dispatch/stop'; body = { operation_id: output.operation.operation_id, expected_control_revision: output.control_revision };
      } else {
        if (!limits) throw Error('Read current native limits first.');
        if (action === 'set' && (this._errors.native_site_limits || !limits.capabilities.writable)) throw Error('Refresh writable gateway settings before applying limits. Another control or recovery may be holding the site.');
        resource = 'native_site_limits'; body = { expected_config_revision: limits.configuration_revision, expected_approval_revision: limits.approval_revision };
        if (action === 'rebaseline') Object.assign(body, { operation: 'rebaseline', confirm_pairing_change: true });
        else if (action === 'reconcile') body.operation = 'reconcile';
        else if (action.startsWith('restore:')) { body.operation = 'restore'; body.snapshot_id = action.slice(8); }
        else {
          const clears = { import_limit_w: 'clear_import_limit', export_limit_w: 'clear_export_limit' };
          for (const key of ['import_limit_w', 'export_limit_w']) if (d[clears[key]]) {
            if (!limits.capabilities.unlimited_supported) throw Error('Restart Home Assistant to finish the PowerSync update before removing a limit.');
            if (d[key].trim() !== '') throw Error('Enter a limit or tick the box to remove it, not both.');
            body[clears[key]] = true;
          } else if (d[key].trim() !== '') {
            const watts = integer(d[key]);
            if (!Number.isInteger(watts) || watts < 0 || watts > 1000000) throw Error('Limits must be whole watts from 0 to 1000000.');
            body[key] = watts;
          }
          if (!['import_limit_w', 'export_limit_w', 'clear_import_limit', 'clear_export_limit'].some(key => key in body)) throw Error('Enter a whole-watt site limit or tick a limit to remove.');
        }
      }
      // Restoring a saved "no limit" also removes a limit, so it needs the same warning.
      const saved = action.startsWith('restore:') ? (limits.snapshots || []).find(item => item.snapshot_id === action.slice(8))?.baseline || {} : {};
      const removes = [['import', 1], ['export', -1]].filter(([name, sign]) => body[`clear_${name}_limit`] || saved[`${name}_limit_w`]?.raw * sign >= 1e9).map(([name]) => name);
      const confirmation = JSON.stringify([action, resource, body]);
      if (this._confirm !== action || this._confirmPayload !== confirmation) {
        this._message = this._confirm === action ? 'Conditions changed. Review the values and tap again to confirm.' : removes.length ? `This removes the ${removes.join(' and ')} limit from the Powerwall gateway. Continue only if your network approval allows it. Tap the same button again to confirm.` : 'Tap the same button again to confirm.';
        this._confirm = action; this._confirmPayload = confirmation; this._render(); return;
      }
      this._confirm = null; this._busy = true; this._message = ''; this._render();
      const targetStorageKey = this._targetStorageKey;
      const targetMode = d.mode;
      body.request_id = globalThis.crypto?.randomUUID?.() ?? `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}-${Math.random().toString(36).slice(2)}`;
      if (this._entryId) body.entry_id = this._entryId;
      const result = await this._hass.callApi('POST', `power_sync/powerwall/${resource}`, body);
      if (result?.success === false) throw Error(result.error || 'Request unconfirmed');
      if (isCurrent()) {
        if (action === 'target' && result?.success === true && targetStorageKey && targetStorageKey === this._targetStorageKey) {
          psStoreSet(targetStorageKey, {
            mode: targetMode,
            power_w: body.power_w,
            minutes: body.duration_seconds / 60,
            target_soc: body.target_soc,
          });
        }
        // A ticked removal must not linger and block or repeat on the next edit.
        if (action === 'set') this._draft.clear_import_limit = this._draft.clear_export_limit = false;
        this._message = action === 'rebaseline' ? 'New gateway confirmed.' : 'Control updated.';
      }
    } catch (error) { if (isCurrent()) this._message = `${((action === 'rebaseline' && this._siteLimitReasonText(error?.body?.error)) || psApiErrorText(error) || 'Request unconfirmed').replace(/\.$/, '')}. Refresh state before another request.`; }
    finally {
      if (isCurrent() && this._busy) await this._refresh(generation);
      if (isCurrent()) { this._busy = false; this._render(); }
    }
  }
  _render() {
    const expanded = [...this.querySelectorAll('[data-advanced-section]')].filter(node => node.open).map(node => node.dataset.advancedSection);
    const focused = this.getRootNode?.()?.activeElement || this.ownerDocument?.activeElement;
    const focus = focused?.dataset?.advancedField ? { key: focused.dataset.advancedField, start: focused.selectionStart, end: focused.selectionEnd } : null;
    const d = this._draft, o = this._output, n = this._limits, disabled = this._busy ? 'disabled' : '';
    const field = (key, label) => `<label class="field"><span class="lab">${label}</span><input type="text" data-advanced-field="${key}" value="${psEsc(d[key])}" ${disabled}></label>`;
    const btn = (key, label, blocked = false) => `<button type="button" class="btn quiet" data-advanced-action="${key}" ${disabled || (blocked ? 'disabled' : '')}>${this._confirm === key ? 'Confirm: ' : ''}${label}</button>`;
    const limitText = key => { const limit = n.limits[key]; return limit.unlimited ? 'no limit' : `${psEsc(limit.value_w ?? 'unknown')} W`; };
    const clearBox = (key, label) => n.capabilities.unlimited_supported ? `<label><input type="checkbox" data-advanced-field="${key}" ${d[key] ? 'checked' : ''} ${disabled}> ${label}</label>` : '';
    const notice = Object.keys(this._errors).map(path => `<p class="hint" role="alert">${psEsc(path.replace(/_/g, ' '))}: ${psEsc(this._errors[path])}. Use Refresh control state to retry.</p>`).join('');
    const max = Math.min(10000, o?.capabilities?.battery_output?.max_power_w ?? 10000);
    const message = this._message ? `<p class="hint" role="status">${psEsc(this._message)}</p>` : '';
    // Keep the gateway confirmation's result beside its button, not below every section.
    const gatewayMessage = n && this._messageAction === 'rebaseline' ? message : '';
    const confirmBlock = n?.capabilities.rebaseline_block_reason;
    this.innerHTML = `<section aria-label="Battery controls">${this._loading.size ? '<p class="hint" role="status">Loading control state…</p>' : ''}${notice}
      ${o?.capabilities?.battery_output?.supported || o?.operation?.active ? `<details class="control-group" data-advanced-section="battery"><summary>Advanced battery controls<small>Exact power, idle and battery-level targets</small></summary><div class="control-group-body"><h4>Battery power and targets</h4><p class="hint">Positive battery watts discharge; negative watts charge; zero holds idle. Total battery power, not per battery or phase: −${max} to ${max} whole W (1000 W = 1 kW). Lower inverter/gateway limits and current solar/load can make an exact target too high or too low, including zero.${o?.capabilities?.battery_output?.up_to_supported ? ' Discharge up to covers only what the home needs after solar, never more than the watts you set, so the battery does not export. When solar covers the home it idles and does not charge from the extra solar. It adjusts about every 10 seconds, so brief import or export can still occur.' : ''} With grid charging off, charging uses spare solar only, up to the watts you set. Reserve and charging limits still apply.</p>
      <label class="field"><span class="lab">Battery control</span><select style="width:100%;min-height:44px" data-advanced-field="mode" ${disabled}>${[['power','Fixed power'], ...(o.capabilities.battery_output.up_to_supported ? [['up_to','Discharge up to']] : []), ...(o.capabilities.battery_output.zero_hold_supported ? [['idle','Idle']] : []), ...(o.capabilities.battery_output.target_soc_supported ? [['charge','Charge to %'],['discharge','Discharge to %']] : [])].map(([value,label]) => `<option value="${value}" ${d.mode === value ? 'selected' : ''}>${label}</option>`).join('')}</select></label>
      ${d.mode === 'idle' ? '' : field('power_w', d.mode === 'up_to' ? 'Maximum discharge power (W)' : 'Battery power (W)')}${field('minutes', 'Maximum duration (1–1440 minutes)')}${d.mode !== 'idle' && o.capabilities.battery_output.target_soc_supported ? field('target_soc', d.mode === 'charge' || d.mode === 'discharge' ? 'Target battery level (1–100%)' : 'Target battery level (1–100%) — optional') : ''}
      <label><input type="checkbox" data-advanced-field="takeover" ${d.takeover ? 'checked' : ''} ${disabled}> Replace an active battery target</label>${btn('target', 'Apply battery target', !o.capabilities.battery_output.supported || !!this._errors.battery_dispatch || this._loading.has('battery_dispatch'))}
      </div></details>` : ''}
      ${o?.operation ? `<p class="hint">Battery target: ${o.operation.output_mode === 'up_to' ? 'up to ' : ''}${psEsc(o.operation.power_w)} W${o.operation.target_soc === undefined ? '' : ` · ${psEsc(o.operation.target_soc)}%`} · ${psEsc(o.operation.phase.replace(/_/g, ' '))}</p>${o.operation.active ? btn('stop', 'Stop this battery target') : ''}` : ''}
      ${n ? `<details class="control-group" data-advanced-section="limits" ${n.transaction && ['prepared','submitted','recovery_required'].includes(n.transaction.phase) ? 'open' : ''}><summary>Site limits<small>Advanced · persistent grid import and export limits</small></summary><div class="control-group-body"><p class="hint">Current import ${limitText('import_limit_w')} · export ${limitText('export_limit_w')}. Zero is a hard limit. Blank fields stay unchanged. These limits persist. Whole-site net watts at the gateway meter, not per battery or phase. Each accepts 0–1,000,000 whole W (5000 W = 5 kW); hardware and connection limits can be lower. Import and export are independent ceilings.</p>
      ${n.capabilities.identity_rebaseline_required ? `<p class="hint">Pairing changed. Controls are blocked, and PowerSync plans with 0 W grid import and export until you confirm the new gateway.</p>${confirmBlock ? `<p class="hint" role="status">Cannot confirm yet: ${psEsc(this._siteLimitReasonText(confirmBlock) || 'another control is active.')}</p>` : ''}${btn('rebaseline', 'Confirm new gateway')}` : ''}${gatewayMessage}${field('import_limit_w', 'Import limit (W)')}${clearBox('clear_import_limit', 'Remove import limit')}${field('export_limit_w', 'Export limit (W)')}${clearBox('clear_export_limit', 'Remove export limit')}${btn('set', 'Apply persistent limits', !n.capabilities.writable || !!this._errors.native_site_limits || this._loading.has('native_site_limits'))}
      ${!n.capabilities.writable ? `<p class="hint" role="status">${psEsc(this._siteLimitBlockMessage(n.capabilities))}</p>` : ''}
      ${(n.snapshots || []).slice(-1).map(s => btn(`restore:${s.snapshot_id}`, 'Restore previous site limits', !n.capabilities.writable)).join('')}
      ${n.transaction ? `<p class="hint">${['prepared','submitted','recovery_required'].includes(n.transaction.phase) ? 'Check the previous change before applying another limit.' : 'Site limits updated.'}</p>${['prepared', 'submitted', 'recovery_required'].includes(n.transaction.phase) ? btn('reconcile', 'Check unresolved write') : ''}` : ''}
      </div></details>` : ''}
      ${this._backup ? `<details class="control-group" data-advanced-section="backup" ${this._backup.operation?.active || this._backup.recovery_required ? 'open' : ''}><summary>Backup preparation<small>Charge ahead of a planned backup window</small></summary><div class="control-group-body"><p class="hint">Charge to full and keep energy ready for a backup window. The house stays connected to the grid.</p>
      ${field('backup_minutes', 'Backup duration (1–1440 minutes)')}${btn('backup_start', 'Prepare backup', !this._backup.capabilities.writable)}
      </div></details>` : ''}
      ${this._backup?.operation ? `<p class="hint">Backup ${psEsc(this._backup.operation.phase)} · ends ${psEsc(new Date(this._backup.operation.ends_at * 1000).toLocaleString())}</p>${this._backup.operation.active ? btn('backup_cancel', 'End this backup window', !this._backup.operation.can_cancel) : ''}` : ''}
      ${this._backup?.recovery_required || this._backup?.operation?.phase === 'recovery_required' ? btn('backup_reconcile', 'Check backup status') : ''}
      ${btn('refresh', 'Refresh control state')}${gatewayMessage ? '' : message}</section>`;
    for (const key of expanded) { const section = this.querySelector(`[data-advanced-section="${key}"]`); if (section) section.open = true; }
    if (focus) { const input = this.querySelector(`[data-advanced-field="${focus.key}"]`); input?.focus({ preventScroll: true }); if (input?.type === 'text' && focus.start != null) input.setSelectionRange(focus.start, focus.end); }
  }
}
if (!customElements.get('power-sync-advanced-controls')) customElements.define('power-sync-advanced-controls', PsAdvancedBatteryControls);

class PsControlsCard extends PsCardBase {
  constructor() {
    super();
    this._duration = null;
    this._customEnabled = null;
    this._hours = null;
    this._minutes = null;
    this._timingMode = 'duration';
    this._until = '';
    this._confirmToken = null;
    this._saveTimer = null;
    this._powerEditing = false;
    this.addEventListener('input', e => {
      if (e.target.dataset?.powerLimit != null) this._onPowerInput(e);
      else this._onTimingInput(e);
    });
    this.addEventListener('change', e => {
      if (e.target.dataset?.powerLimit != null) this._onPowerChange(e);
      else if (e.target.dataset?.timingInput) this._saveCustomDuration();
    });
    this.addEventListener('focusout', e => {
      if (e.target.dataset?.powerLimit != null) { this._powerEditing = false; this._invalidate(); }
    });
    this._confirm = null;
    this._confirmTimer = null;
    this.addEventListener('click', e => this._onClick(e));
  }

  _signature() {
    return `${super._signature()}#${this._duration}|${this._customEnabled}|${this._hours}|${this._minutes}|${this._timingMode}|${this._until}|${this._confirm}|${this._hass?.config?.time_zone}|${Math.floor(Date.now() / 60000)}|${psApiPeek('power_sync/optimization')?.monitoring_mode}`;
  }

  _defaultDuration() {
    // Any saved option is valid here, including ones without their own chip (45, 90…).
    const v = Number(psState(this._hass, this.ents.chargeDuration)?.state);
    return Number.isInteger(v) && v >= 1 && v <= 1440 ? v : 30;
  }

  _render() {
    // Keep the native range element in place while dragging or saving it.
    if (this._powerEditing) return;
    const hass = this._hass, en = this.ents;
    this._initTiming();
    const focused = this.querySelector('[data-timing-input]:focus');
    const focus = focused ? { key: focused.dataset.timingInput, start: focused.selectionStart, end: focused.selectionEnd } : null;
    const data = this._api('power_sync/optimization');
    const monitoring = data ? !!data.monitoring_mode : psState(hass, en.monitoring)?.state === 'on';
    const modeState = psState(hass, en.mode);
    const mode = modeState?.state || 'normal';
    const control = psBatteryControl(modeState);
    const status = modeState?.attributes?.command_status;
    const restoring = status === 'restore_pending';
    const starting = status === 'pending';
    const active = restoring ? ['Restoring…', `${control ? `${control.label}. ` : ''}Restoration is in progress; waiting for confirmation.`]
      : starting ? [mode === 'force_charge' ? 'Starting charge…' : 'Starting discharge…', `${control ? `${control.label}. ` : ''}Waiting for command acknowledgement.`]
      : control ? [control.label, control.message] : PS_MODE_TEXT[mode];
    const remaining = restoring || starting ? NaN : Number(modeState?.attributes?.remaining_minutes);
    const power = psState(hass, en.forcePower);
    const powerKw = Number(power?.state);
    const powerLabel = Number.isFinite(powerKw) ? (powerKw > 0 ? `${powerKw.toFixed(1)} kW` : 'Max') : 'Unavailable';
    if (this._confirm && (this._confirmPower !== power?.state || this._confirmTimezone !== hass?.config?.time_zone)) this._clearConfirm();
    const timing = this._timingRequest();
    const btn = (kind, cls) => {
      const k = PS_CONTROL_KINDS[kind];
      const confirming = this._confirm === kind;
      return `<button type="button" class="btn ${cls}${confirming ? ' confirming' : ''}" data-kind="${kind}">${starting && mode === `force_${kind}` ? `Starting ${kind}…` : confirming ? `Confirm ${k.label.toLowerCase()}` : k.label}</button>`;
    };
    this.innerHTML = `
      ${monitoring ? '<div class="callout cyan"><b>Monitoring mode is on.</b><span>The optimizer won\'t act on its plan, but these controls still change the battery.</span></div>' : ''}
      ${active ? `<div class="callout amber"><b>${psEsc(active[0])}</b><span>${psEsc(active[1])}${Number.isFinite(remaining) ? ` ${psDuration(remaining)} left.` : ''}</span></div>` : ''}
      <h4>Charge &amp; discharge</h4>
      <div class="field"><span class="lab" id="dur-l">Run for</span>
        <div class="chipsel" role="group" aria-labelledby="dur-l">${this._durations().map(m => `<button type="button" data-min="${m}" aria-pressed="${m === this._duration}">${m < 60 ? `${m}m` : `${m / 60}h`}</button>`).join('')}</div>
      </div>
      <div class="row2"><span class="lab" id="cust-l">Custom charge/discharge time<small>Applies to Charge and Discharge</small></span><button type="button" class="switch" role="switch" aria-checked="${this._customOn()}" aria-labelledby="cust-l" data-custom-toggle></button></div>
      ${this._customOn() ? `<div class="chipsel" role="group" aria-label="Custom timing mode"><button type="button" data-timing-mode="duration" aria-pressed="${this._timingMode === 'duration'}">Run for</button><button type="button" data-timing-mode="until" aria-pressed="${this._timingMode === 'until'}">Until</button></div>
      ${this._timingMode === 'duration' ? `<div class="timing-editor"><button type="button" class="tbtn" data-step="custom" data-d="-1" aria-label="Shorten custom duration by one minute">−</button><label><span class="timing-label">Hours</span> <input class="timing-input" type="text" inputmode="numeric" data-timing-input="hours" value="${psEsc(this._hours)}" aria-label="Custom duration hours"></label><label><span class="timing-label">Minutes</span> <input class="timing-input" type="text" inputmode="numeric" data-timing-input="minutes" value="${psEsc(this._minutes)}" aria-label="Custom duration minutes"></label><button type="button" class="tbtn" data-step="custom" data-d="1" aria-label="Lengthen custom duration by one minute">+</button></div>` : `<label class="row2"><span class="lab">Finish at<small>${psEsc(hass?.config?.time_zone || 'Home Assistant timezone unavailable')}</small></span><input class="timing-input clock" type="text" placeholder="HH:mm" maxlength="5" data-timing-input="until" value="${psEsc(this._until)}" aria-label="Finish time HH:mm"></label>`}` : ''}
      <p class="timing-summary" role="status">${psEsc(timing.error || `Charge / Discharge: ${timing.label}`)}</p>
      <div class="actions">
        ${btn('charge', 'primary')}${btn('discharge', 'amber')}${btn('self', 'quiet')}${btn('hold', 'quiet')}
        ${active ? `<button type="button" class="btn danger full${this._confirm === 'restore' ? ' confirming' : ''}" data-kind="restore">${restoring ? 'Restoring…' : this._confirm === 'restore' ? 'Confirm restore normal' : 'Restore normal'}</button>` : ''}
      </div>
      ${power ? `<label class="power-limit"><span class="row2"><span class="lab">Power limit<small>0 = Max · fastest rate allowed</small></span><output class="num" data-power-readout>${powerLabel}</output></span><input type="range" data-power-limit min="${Number(power.attributes?.min ?? 0)}" max="${Number(power.attributes?.max ?? 100)}" step="${Number(power.attributes?.step) || 1}" value="${Number.isFinite(powerKw) ? powerKw : 0}" aria-label="Power limit" aria-valuetext="${powerLabel}" ${Number.isFinite(powerKw) ? '' : 'disabled'}></label>` : ''}
      <p class="hint">Tap a button twice to confirm. Hold charge and Power the home use the Run for preset. Open Advanced battery controls for exact battery watts or Idle.</p>
      ${this._config.advanced || this._advancedBatteryNode ? '<div data-advanced-controls></div>' : ''}`;
    if (this._config.advanced || this._advancedBatteryNode) {
    this._advancedBatteryNode ||= document.createElement('power-sync-advanced-controls');
    this._advancedBatteryNode.entryId = this._config.entry_id;
    this.querySelector('[data-advanced-controls]')?.append(this._advancedBatteryNode);
    this._advancedBatteryNode.hass = hass;
    this._advancedBatteryNode.controlMode = mode;
    }
    if (focus) {
      const input = this.querySelector(`[data-timing-input="${focus.key}"]`);
      input?.focus({ preventScroll: true });
      if (input && focus.start != null) input.setSelectionRange(focus.start, focus.end);
    }
  }

  _initTiming() {
    // Follow the saved duration until a chip is picked: the entity can still be
    // loading, or be changed elsewhere, after this card is created.
    if (!this._durationPicked) this._duration = this._defaultDuration();
    if (this._customEnabled == null) {
      this._customEnabled = psState(this._hass, this.ents.dischargeDuration)?.state === 'Custom';
      const saved = Number(psState(this._hass, this.ents.customDischarge)?.state);
      this._setCustomMinutes(Number.isInteger(saved) && saved >= 1 && saved <= 1440 ? saved : this._duration);
    }
  }

  _customOn() {
    this._initTiming();
    return this._customEnabled;
  }

  _setCustomMinutes(minutes) {
    this._hours = String(Math.floor(minutes / 60));
    this._minutes = String(minutes % 60);
  }

  _customMinutes() {
    if (!/^[0-9]+$/.test(this._hours) || !/^[0-9]+$/.test(this._minutes)) return NaN;
    const hours = Number(this._hours), minutes = Number(this._minutes);
    const total = hours * 60 + minutes;
    return minutes <= 59 && total >= 1 && total <= 1440 ? total : NaN;
  }

  _timingRequest() {
    this._initTiming();
    if (!this._customOn()) return { data: { duration: String(this._duration) }, label: `for ${psDuration(this._duration)}` };
    if (this._timingMode === 'until') {
      const preview = psUntilPreview(this._until, this._hass?.config?.time_zone);
      return preview.error ? preview : { ...preview, data: { until: this._until } };
    }
    const minutes = this._customMinutes();
    return Number.isFinite(minutes)
      ? { data: { duration: String(minutes) }, label: `for ${psDuration(minutes)}` }
      : { error: 'Enter a duration from 1 minute to 24 hours (minutes 0–59).' };
  }

  _clearConfirm() {
    clearTimeout(this._confirmTimer);
    this._confirm = null;
    this._confirmToken = null;
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    this._clearConfirm();
    clearTimeout(this._saveTimer);
  }

  _setCustomEnabled(enabled, preset = this._duration) {
    this._customEnabled = enabled;
    const entity_id = this.ents.dischargeDuration;
    const state = psState(this._hass, entity_id);
    const option = enabled ? 'Custom' : String(preset);
    if (entity_id && state?.attributes?.options?.includes(option) && state.state !== option) {
      this._call('select', 'select_option', { entity_id, option });
    }
  }

  // The chips apply to Charge and Discharge, so save both. One write at a time:
  // overlapping option updates could consume a single skip-reload flag.
  async _pickDuration(minutes) {
    this._duration = minutes;
    this._durationPicked = true;
    this._customEnabled = false;
    const option = String(minutes);
    const save = async entity_id => {
      const state = psState(this._hass, entity_id);
      if (entity_id && state?.attributes?.options?.includes(option) && state.state !== option) {
        await this._call('select', 'select_option', { entity_id, option });
      }
    };
    this._durationSave = (this._durationSave || Promise.resolve()).then(async () => {
      if (this._duration !== minutes) return;
      await save(this.ents.dischargeDuration);
      await save(this.ents.chargeDuration);
    });
    await this._durationSave;
  }

  _onTimingInput(e) {
    const key = e.target.dataset?.timingInput;
    if (!['hours', 'minutes', 'until'].includes(key)) return;
    this[`_${key}`] = e.target.value;
    this._clearConfirm();
    clearTimeout(this._saveTimer);
    this._saveTimer = setTimeout(() => this._saveCustomDuration(), 400);
    this._invalidate();
  }

  _onPowerInput(e) {
    const value = Number(e.target.value);
    if (!Number.isFinite(value)) return;
    this._powerEditing = true;
    this._clearConfirm();
    const label = value > 0 ? `${value.toFixed(1)} kW` : 'Max';
    const output = this.querySelector('[data-power-readout]');
    if (output) output.textContent = label;
    e.target.setAttribute('aria-valuetext', label);
  }

  async _onPowerChange(e) {
    this._powerEditing = true;
    this._clearConfirm();
    try {
      const id = this.ents.forcePower, state = psState(this._hass, id);
      const value = Number(e.target.value);
      if (!state || !Number.isFinite(Number(state.state)) || !Number.isFinite(value)) return;
      const min = Number(state.attributes?.min ?? 0), max = Number(state.attributes?.max ?? 100);
      const next = Math.round(Math.max(min, Math.min(max, value)) * 100) / 100;
      if (next !== Number(state.state)) await this._call('number', 'set_value', { entity_id: id, value: next });
    } finally {
      this._powerEditing = false;
      this._invalidate();
    }
  }

  _saveCustomDuration() {
    if (this._timingMode !== 'duration') return;
    const value = this._customMinutes(), id = this.ents.customDischarge;
    if (id && Number.isFinite(value) && Number(psState(this._hass, id)?.state) !== value) {
      this._call('number', 'set_value', { entity_id: id, value });
    }
  }

  _durations() {
    const opts = psState(this._hass, this.ents.chargeDuration)?.attributes?.options;
    const allowed = Array.isArray(opts) ? new Set(opts.map(Number)) : null;
    const list = PS_DURATIONS.filter(m => !allowed || allowed.has(m));
    return [...(list.length ? list : PS_DURATIONS), ...PS_LONG_DURATIONS];
  }

  _armConfirm(kind, token) {
    this._confirm = kind;
    this._confirmToken = token;
    this._confirmPower = psState(this._hass, this.ents.forcePower)?.state;
    this._confirmTimezone = this._hass?.config?.time_zone;
    clearTimeout(this._confirmTimer);
    this._confirmTimer = setTimeout(() => { this._confirm = null; this._invalidate(); }, PS_CONFIRM_MS);
    this._invalidate();
  }

  _onClick(e) {
    const hass = this._hass, en = this.ents;
    this._initTiming();
    const chip = e.target.closest('button[data-min]');
    if (chip) { this._pickDuration(Number(chip.dataset.min)); this._clearConfirm(); this._invalidate(); return; }
    const timingMode = e.target.closest('[data-timing-mode]');
    if (timingMode) { this._timingMode = timingMode.dataset.timingMode; this._clearConfirm(); this._invalidate(); return; }
    if (e.target.closest('[data-custom-toggle]')) {
      this._setCustomEnabled(!this._customOn());
      this._clearConfirm();
      this._invalidate();
      return;
    }
    const step = e.target.closest('button[data-step]');
    if (step) {
      this._clearConfirm();
      if (step.dataset.step === 'custom') {
        const value = this._customMinutes();
        if (!Number.isFinite(value)) return;
        this._setCustomMinutes(Math.max(1, Math.min(1440, value + Number(step.dataset.d))));
        this._saveCustomDuration();
      }
      this._invalidate();
      return;
    }
    const b = e.target.closest('button[data-kind]');
    if (!b) return;
    const kind = b.dataset.kind;
    const customKind = kind === 'charge' || kind === 'discharge';
    const timing = customKind ? this._timingRequest() : { data: { duration: String(this._duration) }, label: `for ${psDuration(this._duration)}` };
    if (kind !== 'restore' && timing.error) { this._clearConfirm(); this._toast(timing.error); this._invalidate(); return; }
    const kw = Number(psState(hass, en.forcePower)?.state);
    const data = { ...timing.data };
    if (customKind && Number.isFinite(kw) && kw > 0) data.power_w = Math.round(kw * 1000);
    const token = JSON.stringify([kind, data, timing.label]);
    if (this._confirm !== kind || this._confirmToken !== token) { this._armConfirm(kind, token); return; }
    this._clearConfirm();
    if (kind === 'restore') {
      this._call('power_sync', 'restore_normal').then(ok => ok && this._toast('Restoring normal operation'));
      this._invalidate();
      return;
    }
    const k = PS_CONTROL_KINDS[kind];
    this._call('power_sync', k.service, data).then(ok => ok && this._toast(`${k.label} requested ${timing.label}`));
    this._invalidate();
  }

}

function psBatteryEfficiencySummary(value) {
  if (!value || !Number.isFinite(value.physical_round_trip_efficiency)) return '';
  const applied = (value.physical_round_trip_efficiency * 100).toFixed(1);
  const measured = Number.isFinite(value.candidate_round_trip_efficiency)
    ? (value.candidate_round_trip_efficiency * 100).toFixed(1) : null;
  const evidence = value.state === 'disabled' ? 'Automatic learning is off.'
    : `${value.valid_cycles || 0} valid cycles over ${value.distinct_days || 0} days. ${Math.round((value.confidence || 0) * 100)}% learning confidence.`;
  const estimate = measured === null ? 'No measured estimate yet.'
    : value.state === 'learning' ? `Preliminary round-trip estimate is ${measured}%.`
      : `Measured round-trip estimate is ${measured}%.`;
  const plan = (value.planning_source || value.state) === 'learned'
    ? `This plan uses ${applied}% battery round-trip efficiency after gradual adjustment.`
    : `This plan assumes ${applied}% battery round-trip efficiency.`;
  return `${plan} ${estimate} ${evidence}`;
}

// ─── Optimizer plan ──────────────────────────────────────────────
// Last 12 hours measured (history), next 24 hours planned (optimizer).

class PsPlanCard extends PsCardBase {
  constructor() {
    super();
    this._wantsResize = true;
    this._hist = {};
    this._histAt = 0;
    this._scrubT = null;
    this._geo = null;
    this._model = null;
  }

  refresh() {
    psApi(this._hass, 'power_sync/optimization', PS_API_TTL_MS, true).then(() => {
      this._invalidate();
      this._toast('Plan refreshed');
    });
  }

  _signature() {
    const data = psApiPeek('power_sync/optimization');
    return `${super._signature()}|${this._hass?.config?.currency}|${data?.last_optimization || ''}|${data?.monitoring_mode}|${data?.enabled}|${data?.current_action || ''}|${data?.effective_current_action || ''}|${data?.command_failure?.command || ''}:${data?.command_failure?.reason || ''}|${psBatteryEfficiencySummary(data?.battery_efficiency_learning)}|${this._histAt}`;
  }

  _loadHistory() {
    const en = this.ents;
    if (Date.now() - this._histAt < PS_HISTORY_TTL_MS) return;
    this._histAt = Date.now();
    psHistory(this._hass, [en.soc, en.battery, en.grid, en.solar, en.ev, en.importPrice, en.exportPrice], new Date(Date.now() - 12.5 * 3_600_000))
      .then(hist => { this._hist = hist; this._histAt = Date.now(); this._invalidate(); });
  }

  _buildModel(data) {
    const hass = this._hass, en = this.ents;
    const now = new Date();
    const nowH = psHoursFromMidnight(now, now);
    const { rows, interval } = psSchedule(data);
    const H = this._hist;
    const toH = ms => psHoursFromMidnight(new Date(ms), now);
    const fromH = h => new Date(new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime() + h * 3_600_000).getTime();
    const plan = rows.map(r => ({ ...r, h: toH(r.t) }));
    const planAt = h => {
      let row = null;
      for (const r of plan) { if (r.h <= h + 1e-6) row = r; else break; }
      return row && h < row.h + interval / 60 ? row : null;
    };
    const unitMinor = s => {
      const unit = String(psState(hass, s)?.attributes?.unit_of_measurement || '').toLowerCase();
      return /c\/|p\/|cent|pence/.test(unit) ? 1 : 100;
    };
    const histVal = (id, h, scale = 1) => {
      const v = psAt(H[id], fromH(h));
      return Number.isFinite(v) ? v * scale : NaN;
    };
    const kwScale = id => (String(psState(hass, id)?.attributes?.unit_of_measurement || '').toLowerCase() === 'w' ? 0.001 : 1);
    const socLive = psNum(hass, en.soc);
    const m = {
      nowH, interval, plan,
      start: nowH - 12, end: nowH + 24,
      imp: h => (h < nowH ? histVal(en.importPrice, h, unitMinor(en.importPrice)) : planAt(h)?.imp ?? NaN),
      exp: h => (h < nowH ? histVal(en.exportPrice, h, unitMinor(en.exportPrice)) : planAt(h)?.exp ?? NaN),
      exportValue: h => {
        const r = h >= nowH ? planAt(h) : null;
        return r && Number.isFinite(r.exp) ? Math.max(r.exp, r.exportValuePrice) : NaN;
      },
      soc: h => {
        if (h <= nowH) {
          const v = histVal(en.soc, h);
          return Number.isFinite(v) ? v : (Math.abs(h - nowH) < 0.25 ? socLive : NaN);
        }
        const r = planAt(h);
        return r ? r.soc : NaN;
      },
      act: h => {
        if (h < nowH) {
          const bp = histVal(en.battery, h, kwScale(en.battery));
          const g = histVal(en.grid, h, kwScale(en.grid));
          if (!Number.isFinite(bp)) return '';
          if (bp < -0.3) {
            const solar = histVal(en.solar, h, kwScale(en.solar));
            // Measured flows have a 300 W deadband. Only identify solar
            // when it can cover charging and grid import is negligible.
            return Number.isFinite(g) && g <= 0.3 && Number.isFinite(solar) && solar > 0.3 && solar >= -bp - 0.3 ? 'solar' : 'charge';
          }
          if (bp > 0.3) return Number.isFinite(g) && g < -0.3 ? 'export' : 'self';
          return 'hold';
        }
        return planAt(h)?.act || '';
      },
    };
    // A past car cell shows the measured charging power averaged over its
    // quarter-hour. No readings at all stays unknown, not "None".
    const pastCar = new Map();
    m.car = h => {
      if (h >= nowH) return planAt(h)?.evKw || 0;
      const start = Math.floor(h * 4) / 4;
      if (!pastCar.has(start)) {
        const scale = kwScale(en.ev);
        const kw = [];
        for (let i = 0; i < 15; i++) {
          const t = start + (i + 0.5) / 60;
          if (t >= nowH) break;
          const v = histVal(en.ev, t, scale);
          if (Number.isFinite(v)) kw.push(Math.max(0, v));
        }
        const avg = kw.length ? kw.reduce((a, b) => a + b, 0) / kw.length : NaN;
        // Ignore charger standby draw.
        pastCar.set(start, avg < 0.1 ? 0 : avg);
      }
      return pastCar.get(start);
    };
    // A past cell covers a quarter-hour, so show what the battery mostly did in
    // it. A single reading can land in the short gap at a price change, when an
    // export pauses until the new price arrives, and label the whole cell wrong.
    const pastCells = new Map();
    m.cellAct = h => {
      if (h >= nowH) return m.act(h);
      const start = Math.floor(h * 4) / 4;
      if (!pastCells.has(start)) {
        const counts = new Map();
        for (let i = 0; i < 15; i++) {
          const t = start + (i + 0.5) / 60;
          if (t >= nowH) break;
          const a = m.act(t);
          counts.set(a, (counts.get(a) || 0) + 1);
        }
        const top = [...counts].reduce((a, b) => (b[1] > a[1] ? b : a), ['', 0]);
        pastCells.set(start, counts.size ? top[0] : m.act(h));
      }
      return pastCells.get(start);
    };
    m.hasCar = plan.some(r => r.evKw > 0);
    // Keep the row after the last planned charge, while it is still in view.
    for (let h = Math.floor(m.start * 4) / 4; !m.hasCar && h < nowH; h += 0.25) m.hasCar = m.car(h) > 0;
    m.hasExportValue = plan.some(r => r.exportValuePrice > r.exp);
    m.bonus = psExportOffer(hass, en);
    const prices = [];
    for (let h = m.start; h < m.end; h += 0.25) prices.push(m.imp(h), m.exp(h), m.exportValue(h));
    for (const r of plan) {
      if (r.h + interval / 60 > nowH && r.h < m.end) prices.push(r.exportValuePrice);
    }
    const finite = prices.filter(Number.isFinite);
    m.pMin = Math.min(0, ...finite);
    m.pMax = psNiceMax(finite, 20);
    if (m.pMin < 0) m.pMin = -psNiceMax(finite.filter(v => v < 0).map(v => -v), 5);
    return m;
  }

  _render() {
    const hass = this._hass;
    // Each refresh rebuilds this card; keep the reader's open section open.
    const reserve = this.querySelector('details.res');
    if (reserve) this._reserveOpen = reserve.open;
    const data = this._api('power_sync/optimization');
    this._loadHistory();
    if (!data) {
      this.innerHTML = '<p class="empty">Loading the optimizer plan.</p>';
      this._model = null;
      return;
    }
    if (!data.schedule?.timestamps?.length) {
      this.innerHTML = `<p class="empty">${psEsc(data.status_message || 'The optimizer has no plan yet. It plans again within a few minutes.')}</p>`;
      this._model = null;
      return;
    }
    const m = this._model = this._buildModel(data);
    const now = Date.now();
    const unit = psMinorUnit(hass);
    const curKey = psActionKey(data.effective_current_action || data.current_action);
    const nextChange = psNextChange(data, curKey, now);
    const nowRunEnd = psPlannedRunEnd(m.plan, m.interval, curKey, now);
    // The live command can change before the cached optimizer API updates.
    // Match Battery controls, keeping a request distinct from measured export.
    const modeState = psState(hass, this.ents.mode);
    const control = psBatteryControl(modeState);
    const status = modeState?.attributes?.command_status;
    const remaining = Number(modeState?.attributes?.remaining_minutes);
    const controlText = control
      ? status === 'restore_pending' ? 'Restoring…'
        : status === 'pending' ? 'Waiting for command acknowledgement'
        : `${control.message}${Number.isFinite(remaining) ? ` ${psDuration(remaining)} left.` : ''}`
      : curKey ? `${curKey === 'self' ? 'Self-consumption' : PS_ACT[curKey][0]}${nowRunEnd ? ` until ${psWhen(hass, nowRunEnd)}` : ''}` : '';
    const floor = psPercent(data.reserve_visibility?.active_software_floor_percent);
    const zerohero = data.daily_cost_breakdown?.zerohero;
    const bonusCap = zerohero?.status === 'enabled' && zerohero.bonus_export_cap_kwh != null
      ? Number(zerohero.bonus_export_cap_kwh) : NaN;
    const hasBonusCap = Number.isFinite(bonusCap) && bonusCap >= 0;
    const actChip = key => (key === 'charge' ? 'gr' : key === 'export' ? 'rd' : key === 'self' ? 'pu' : '');
    const chips = [
      `<span class="chip ${data.monitoring_mode ? 'cy' : data.enabled ? 'gr' : ''}"><span>Optimiser</span><b>${data.monitoring_mode ? 'Monitoring only' : data.enabled ? psEsc(PS_OPT_GOALS.find(g => g.id === psOptimizerGoal(hass, {}, data)).title) : 'Off'}</b></span>`,
      controlText ? `<span class="chip ${control ? 'am' : actChip(curKey)}"><span>Current control</span><b>${psEsc(controlText)}</b></span>` : '',
      psCommandFailureChip(data.command_failure),
      nextChange ? `<span class="chip ${actChip(nextChange.key)}"><span>Next control</span><b>${psEsc(PS_ACT[nextChange.key][0])} ${psEsc(psWhen(hass, nextChange.t))}</b></span>` : '',
      data.last_optimization ? `<span class="chip"><span>Optimized</span><b class="num">${psEsc(psTime(hass, data.last_optimization))}</b></span>` : '',
      Number.isFinite(floor) && floor > 0 ? `<span class="chip"><span>Export floor</span><b class="num">${Math.round(floor)}%</b></span>` : '',
      hasBonusCap ? `<span class="chip"><span>Super Export bonus cap</span><b class="num">${psFix(bonusCap)} kWh/day</b></span>` : '',
      Number.isFinite(Number(data.predicted_cost)) ? `<span class="chip"><span>Cost today</span><b class="num">${psEsc(psMoney(hass, data.predicted_cost))}</b></span>` : '',
      Number.isFinite(Number(data.predicted_savings)) && Number(data.predicted_savings) > 0 ? `<span class="chip gr"><span>Saved today</span><b class="num">${psEsc(psMoney(hass, data.predicted_savings))}</b></span>` : '',
      data.planning ? `<span class="chip cy"><span>Plan</span><b>${data.planning.state === 'queued' ? 'Queued' : 'Calculating'}</b></span>`
        : data.is_stale || data.optimization_status === 'stale' ? '<span class="chip am"><span>Plan</span><b>Out of date</b></span>'
        : data.optimization_status === 'degraded' ? '<span class="chip am"><span>Plan</span><b>Optimizer degraded</b></span>' : '',
    ].join('');

    // Upcoming charge and export windows.
    const wins = [
      ...psWindows(m.plan, m.interval, 'charge', now).map(w => ({ ...w, kind: 'charge' })),
      ...psWindows(m.plan, m.interval, 'solar', now).map(w => ({ ...w, kind: 'solar' })),
      ...psWindows(m.plan, m.interval, 'export', now).map(w => ({ ...w, kind: 'export' })),
    ].filter(w => w.start < now + 36 * 3_600_000).sort((a, b) => a.start - b.start).slice(0, 4);
    const winHtml = wins.map(w => {
      const charging = w.kind !== 'export';
      const kw = w.rows.map(r => (charging ? r.chargeKw : r.exportKw));
      const hours = r => Math.max(0, Math.min(r.t + m.interval * 60_000, w.end) - Math.max(r.t, w.start)) / 3_600_000;
      const kwh = w.rows.reduce((a, r, i) => a + kw[i] * hours(r), 0);
      const gridKnown = w.rows.every(r => Number.isFinite(r.gridChargeKw));
      const gridKwh = charging ? w.rows.reduce((a, r) => a + (Number.isFinite(r.gridChargeKw) ? r.gridChargeKw : r.chargeKw) * hours(r), 0) : 0;
      const money = w.rows.reduce((a, r) => {
        const p = charging ? r.imp : r.exportValuePrice;
        const e = (charging ? (Number.isFinite(r.gridChargeKw) ? r.gridChargeKw : r.chargeKw) : r.exportKw) * hours(r);
        return Number.isFinite(p) ? a + e * p / 100 : a;
      }, 0);
      const pricedKwh = charging ? gridKwh : kwh;
      const hasPrice = w.rows.some(r => Number.isFinite(charging ? r.imp : r.exportValuePrice));
      const avg = hasPrice && pricedKwh > 0 ? money / pricedKwh * 100 : NaN;
      const soc0 = w.rows[0]?.soc, soc1 = w.rows[w.rows.length - 1]?.soc;
      const socText = Number.isFinite(soc0) && Number.isFinite(soc1)
        ? (Math.abs(soc1 - soc0) < 1 ? `holds ${Math.round(soc0)}%` : `${Math.round(soc0)}% to ${Math.round(soc1)}%`) : '';
      const peak = Math.max(0, ...kw);
      const low = Math.max(0, Math.min(...kw));
      const peakText = psKwText(peak);
      const lowText = psKwText(low);
      // A contiguous action can have a different target in every slot. Showing
      // only its peak makes a varying export look like a steady power request.
      const powerText = peak > 0 ? (lowText === peakText ? peakText : `${lowText}–${peakText}`) : '';
      const gridText = charging && gridKnown && gridKwh > 0 && gridKwh < kwh - 0.01 ? `${psFix(gridKwh)} kWh from grid` : '';
      const desc = [psDuration((w.end - w.start) / 60_000), socText, powerText, `${psFix(kwh, kwh < 1 ? 2 : 1)} kWh`, gridText].filter(Boolean).join(', ');
      return `<div class="win"><span class="tag ${w.kind}">${PS_ACT[w.kind][0]}</span><div><b>${psEsc(psWhen(hass, w.start))}–${psEsc(psTime(hass, w.end))}</b><div class="d">${psEsc(desc)}</div></div><div class="c">${psEsc(psMoney(hass, hasPrice || gridKnown && gridKwh === 0 ? money : NaN))}${Number.isFinite(avg) ? `<small>${avg.toFixed(1)} ${unit} avg</small>` : ''}</div></div>`;
    }).join('') || '<p class="empty">No charge or export windows planned in the next day and a half.</p>';

    const rv = data.reserve_visibility || {};
    const pct = v => (Number.isFinite(psPercent(v)) ? `${Math.round(psPercent(v))}%` : null);
    const resRows = [
      ['Export floor in use', pct(rv.active_software_floor_percent)],
      ['Floor before cheap charging', rv.pre_refill_export_floor && pct(rv.pre_refill_export_floor.lowest_floor_percent)
        ? `${pct(rv.pre_refill_export_floor.lowest_floor_percent)} until ${psTime(hass, new Date(rv.pre_refill_export_floor.eased_until))}`
        : null],
      ['Recommended floor', pct(rv.recommended_percent)],
      ['Your minimum', pct(rv.manual_minimum_percent)],
      ['Hardware reserve', pct(rv.hardware_baseline_percent)],
      ['Applies recommended floor', rv.auto_apply_enabled == null ? null : rv.auto_apply_enabled ? 'Yes' : 'No'],
    ].filter(([, v]) => v != null);

    const legend = [
      '<span><i style="--c:var(--cyan)"></i>Import price</span>',
      `<span><i class="dash" style="--c:var(--red)"></i>${m.bonus || m.hasExportValue ? 'Base export price' : 'Export price'}</span>`,
      m.hasExportValue ? '<span><i class="dash" style="--c:var(--yellow)"></i>Planned export value (quota applies)</span>' : '',
      '<span><i class="line" style="--c:var(--green)"></i>Charge level</span>',
      '<span><i style="--c:var(--green)"></i>Charge</span>',
      '<span><i style="--c:var(--yellow)"></i>Solar charge</span>',
      '<span><i style="--c:var(--purple)"></i>Power the home</span>',
      '<span><i style="--c:var(--hold)"></i>Hold</span>',
      '<span><i style="--c:var(--red)"></i>Export</span>',
      m.hasCar ? '<span><i style="--c:var(--blue)"></i>Car charging</span>' : '',
    ].join('');

    const efficiencySummary = psBatteryEfficiencySummary(data.battery_efficiency_learning);
    this.innerHTML = `
      <div class="chips">${chips}</div>
      <div class="scrub" aria-live="polite">
        <div><span>Time</span><b data-sc="t"></b></div>
        <div><span>Import</span><b data-sc="i"></b></div>
        <div><span>${m.bonus || m.hasExportValue ? 'Base export' : 'Export'}</span><b data-sc="e"></b></div>
        ${m.hasExportValue ? '<div><span>Planned export</span><b data-sc="v"></b></div>' : ''}
        <div><span>Battery</span><b class="actv" data-sc="a"></b></div>
        <div><span>Charge level</span><b data-sc="s"></b></div>
        ${m.hasCar ? '<div><span>Car</span><b data-sc="c"></b></div>' : ''}
      </div>
      <svg class="dayline" role="img" tabindex="0" aria-label="Import and export prices with the battery's measured and planned charge level. Use the left and right arrow keys to step through the hours."></svg>
      <div class="legend" aria-hidden="true">${legend}</div>
      ${psExportOfferHtml(hass, m.bonus)}
      ${efficiencySummary ? `<p class="hint">${psEsc(efficiencySummary)}</p>` : ''}
      <div class="plan-foot">
        <div class="windows">${winHtml}${hasBonusCap ? `<p class="hint">The daily cap limits premium-rate energy, not total export. ${zerohero.bonus_export_kwh_remaining != null && Number.isFinite(Number(zerohero.bonus_export_kwh_remaining)) ? `${psFix(zerohero.bonus_export_kwh_remaining)} kWh remaining today. ` : ''}Export earnings include the allowance shared with solar export.</p>` : ''}</div>
        ${resRows.length ? `<details class="res"${this._reserveOpen ? ' open' : ''}><summary>Reserve details</summary><dl class="kv">${resRows.map(([k, v]) => `<dt>${psEsc(k)}</dt><dd>${psEsc(v)}</dd>`).join('')}</dl></details>` : ''}
      </div>`;
    const svg = this.querySelector('svg.dayline');
    svg.addEventListener('pointermove', e => {
      if (!this._geo) return;
      const r = svg.getBoundingClientRect(), g = this._geo;
      this._setScrub(m.start + ((e.clientX - r.left - g.L) / (g.W - g.L - g.R)) * (m.end - m.start));
    });
    svg.addEventListener('pointerleave', () => this._setScrub(null));
    svg.addEventListener('blur', () => this._setScrub(null));
    svg.addEventListener('keydown', e => {
      if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') {
        e.preventDefault();
        const base = this._scrubT ?? Math.floor(m.nowH * 4) / 4;
        this._setScrub(base + (e.key === 'ArrowRight' ? 0.5 : -0.5));
      } else if (e.key === 'Escape') this._setScrub(null);
    });
  }

  _draw() {
    const m = this._model;
    const svg = this.querySelector('svg.dayline');
    if (!m || !svg) return;
    const W = svg.clientWidth, H = svg.clientHeight;
    if (!W) return;
    const css = n => psCss(svg, n);
    svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
    svg.textContent = '';
    const narrow = W < 560, L = narrow ? 28 : 50, R = narrow ? 34 : 44, T = 18, bandH = 10, axisH = 22;
    const carY = H - axisH - bandH - 6;
    const actY = m.hasCar ? carY - bandH - 4 : carY;
    const plotB = actY - 10;
    const x = t => L + ((t - m.start) / (m.end - m.start)) * (W - L - R);
    const yP = p => T + (1 - (p - m.pMin) / (m.pMax - m.pMin)) * (plotB - T);
    const yS = s => T + (1 - s / 100) * (plotB - T);
    this._geo = { x, L, R, W, yP, yS };
    const hass = this._hass, now = new Date();

    psSvg('rect', { x: L, y: T, width: Math.max(0, x(m.nowH) - L), height: plotB - T, fill: css('--past') }, svg);
    for (const day of [24, 48]) {
      if (day > m.start && day < m.end) {
        psSvg('line', { x1: x(day), x2: x(day), y1: T, y2: carY + bandH, stroke: css('--border-hi') }, svg);
        psSvg('text', { x: x(day) + 6, y: T + 2, class: 'day-lbl' }, svg).textContent = psFmtHour(hass, day, now).replace(/\s.*$/, '');
      }
    }
    if (m.start < 0) {
      psSvg('line', { x1: x(0), x2: x(0), y1: T, y2: carY + bandH, stroke: css('--border-hi') }, svg);
      psSvg('text', { x: x(0) + 6, y: T + 2, class: 'day-lbl' }, svg).textContent = 'Today';
    }
    psTicks(m.pMin, m.pMax, 3).forEach(p => {
      psSvg('line', { x1: L, x2: W - R, y1: yP(p), y2: yP(p), stroke: p === 0 ? css('--border-hi') : css('--grid-line') }, svg);
      psSvg('text', { x: L - 6, y: yP(p) + 4, 'text-anchor': 'end' }, svg).textContent = `${p}${narrow ? '' : psMinorUnit(hass)}`;
    });
    [0, 50, 100].forEach(s => { psSvg('text', { x: W - R + 6, y: yS(s) + 4 }, svg).textContent = `${s}%`; });

    // Prices as steps.
    const seg = (fn) => {
      let d = '';
      let pen = false;
      for (let t = m.start; t < m.end; t += 0.25) {
        const v = fn(t), t2 = Math.min(t + 0.25, m.end);
        if (!Number.isFinite(v)) { pen = false; continue; }
        d += `${pen ? 'L' : 'M'}${x(t)},${yP(v)} L${x(t2)},${yP(v)} `;
        pen = true;
      }
      return d;
    };
    const li = seg(m.imp), le = seg(m.exp);
    if (li) {
      let fill = '';
      let open = false;
      for (let t = m.start; t < m.end; t += 0.25) {
        const v = m.imp(t), t2 = Math.min(t + 0.25, m.end);
        if (!Number.isFinite(v)) {
          if (open) { fill += `L${x(t)},${yP(0)} Z `; open = false; }
          continue;
        }
        if (!open) { fill += `M${x(t)},${yP(0)} `; open = true; }
        fill += `L${x(t)},${yP(v)} L${x(t2)},${yP(v)} `;
      }
      if (open) fill += `L${x(m.end)},${yP(0)} Z`;
      psSvg('path', { d: fill, fill: css('--import-fill') }, svg);
      psSvg('path', { d: li, fill: 'none', stroke: css('--cyan'), 'stroke-width': 1.75 }, svg);
    }
    if (le) psSvg('path', { d: le, fill: 'none', stroke: css('--red'), 'stroke-width': 1.25, 'stroke-dasharray': '4 3' }, svg);
    if (m.hasExportValue) {
      // Retain exact plan boundaries, including a partially used five-minute
      // quota interval. Do not cover the base line or invent past premiums.
      let value = '', previousEnd = NaN;
      for (const r of m.plan) {
        const start = Math.max(m.nowH, m.start, r.h);
        const end = Math.min(m.end, r.h + m.interval / 60);
        if (start >= end || !(r.exportValuePrice > r.exp)) continue;
        value += `${Math.abs(previousEnd - start) < 1e-6 ? 'L' : 'M'}${x(start)},${yP(r.exportValuePrice)} L${x(end)},${yP(r.exportValuePrice)} `;
        previousEnd = end;
      }
      if (value) psSvg('path', { d: value, fill: 'none', stroke: css('--yellow'), 'stroke-width': 1.75, 'stroke-dasharray': '2 3' }, svg);
    }

    // Charge level: solid measured, dashed planned.
    const past = [], fut = [];
    for (let t = m.start; t <= m.end + 0.001; t += 0.25) {
      const tt = Math.min(t, m.end), v = m.soc(tt);
      if (!Number.isFinite(v)) continue;
      (tt <= m.nowH ? past : fut).push([x(tt), yS(v)]);
    }
    const nowSoc = m.soc(m.nowH);
    if (Number.isFinite(nowSoc)) { past.push([x(m.nowH), yS(nowSoc)]); fut.unshift([x(m.nowH), yS(nowSoc)]); }
    const all = [...past, ...fut];
    if (all.length > 1) {
      psSvg('path', { d: `M${all.map(p => p.join(',')).join(' L')} L${all[all.length - 1][0]},${plotB} L${all[0][0]},${plotB} Z`, fill: css('--soc-fill') }, svg);
    }
    if (past.length > 1) psSvg('path', { d: `M${past.map(p => p.join(',')).join(' L')}`, fill: 'none', stroke: css('--green'), 'stroke-width': 2.5, 'stroke-linecap': 'round', 'stroke-linejoin': 'round' }, svg);
    if (fut.length > 1) psSvg('path', { d: `M${fut.map(p => p.join(',')).join(' L')}`, fill: 'none', stroke: css('--green'), 'stroke-width': 2, 'stroke-dasharray': '5 4', 'stroke-linecap': 'round' }, svg);

    const data = psApiPeek('power_sync/optimization');
    const floor = psPercent(data?.reserve_visibility?.active_software_floor_percent);
    if (Number.isFinite(floor) && floor > 0) {
      psSvg('line', { x1: L, x2: W - R, y1: yS(floor), y2: yS(floor), stroke: css('--fg-2'), 'stroke-dasharray': '2 4', opacity: 0.6 }, svg);
      if (!narrow) psSvg('text', { x: L + 6, y: yS(floor) - 5 }, svg).textContent = `Export floor ${Math.round(floor)}%`;
    }
    const future = m.plan.filter(r => r.h > m.nowH && r.h <= m.end && Number.isFinite(r.soc));
    if (future.length) {
      const low = future.reduce((a, b) => (b.soc < a.soc ? b : a));
      if (Number.isFinite(nowSoc) && low.soc < nowSoc - 1) {
        psSvg('circle', { cx: x(low.h), cy: yS(low.soc), r: 3.5, fill: css('--card'), stroke: css('--green'), 'stroke-width': 1.5 }, svg);
        psSvg('text', { x: x(low.h), y: yS(low.soc) - 8, 'text-anchor': 'middle' }, svg).textContent = `${Math.round(low.soc)}%`;
      }
    }

    // Action and car bands. Cells sit on clock quarter-hours, like the
    // scrub readout: anchoring them to the moving "now" re-sampled measured
    // history on every live update and made past cells change colour.
    for (let t = Math.floor(m.start * 4) / 4; t < m.end - 0.001; t += 0.25) {
      const a = m.cellAct(t + 0.01);
      const x0 = x(Math.max(t, m.start));
      const w = Math.max(0, x(t + 0.25) - x0 - 0.6), op = t < m.nowH - 0.01 ? 0.45 : 1;
      if (a) psSvg('rect', { x: x0 + 0.3, y: actY, width: w, height: bandH, fill: css(PS_ACT[a][1]), opacity: op }, svg);
      if (m.hasCar && m.car(t + 0.01) > 0) psSvg('rect', { x: x0 + 0.3, y: carY, width: w, height: bandH, fill: css('--blue'), opacity: op }, svg);
    }
    if (m.hasCar) psSvg('rect', { x: L, y: carY, width: W - L - R, height: bandH, fill: 'none', stroke: css('--border-subtle'), rx: 2 }, svg);
    if (!narrow) {
      psSvg('text', { x: L - 6, y: actY + 9, 'text-anchor': 'end', class: 'row-lbl' }, svg).textContent = 'Battery';
      if (m.hasCar) psSvg('text', { x: L - 6, y: carY + 9, 'text-anchor': 'end', class: 'row-lbl' }, svg).textContent = 'Car';
    }
    const hourLabel = h => psTime(hass, new Date(new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime() + h * 3_600_000));
    // "12:00 PM" needs more room than "12:00", so space labels by their width.
    const labelW = Math.max(...[0, 12].map(h => hourLabel(h).length)) * 6.8 + 8;
    const step = [3, 6, 12].find(n => (n / (m.end - m.start)) * (W - L - R) >= labelW) || 12;
    for (let h = Math.ceil(m.start / step) * step; h <= m.end; h += step) {
      const label = hourLabel(h);
      psSvg('text', { x: x(h), y: H - 4, 'text-anchor': 'middle' }, svg).textContent = label;
    }
    psSvg('line', { x1: x(m.nowH), x2: x(m.nowH), y1: T - 6, y2: carY + bandH, stroke: css('--fg'), 'stroke-width': 1.25 }, svg);
    if (Number.isFinite(nowSoc)) psSvg('circle', { cx: x(m.nowH), cy: yS(nowSoc), r: 5, fill: css('--green'), stroke: css('--card'), 'stroke-width': 2 }, svg);
    psSvg('text', { x: x(m.nowH) + 6, y: T + 2, class: 'lbl-now' }, svg).textContent = 'Now';
    const g = psSvg('g', { 'data-scrub': '', 'pointer-events': 'none' }, svg);
    psSvg('line', { 'data-l': '', y1: T, y2: carY + bandH, stroke: css('--cyan'), 'stroke-dasharray': '2 3' }, g);
    psSvg('circle', { 'data-p': '', r: 4, fill: css('--cyan'), stroke: css('--card'), 'stroke-width': 2 }, g);
    psSvg('circle', { 'data-s': '', r: 4, fill: css('--green'), stroke: css('--card'), 'stroke-width': 2 }, g);
    this._setScrub(this._scrubT);
  }

  _setScrub(t) {
    const m = this._model;
    if (!m) return;
    const hass = this._hass, unit = psMinorUnit(hass);
    const isNow = t == null;
    const tt = isNow ? m.nowH : Math.max(m.start, Math.min(m.end - 0.01, t));
    this._scrubT = isNow ? null : tt;
    const q = isNow ? m.nowH : tt >= m.nowH ? tt : Math.floor(tt * 4) / 4;
    const set = (k, text, color) => {
      const el = this.querySelector(`[data-sc="${k}"]`);
      if (!el) return;
      el.textContent = text;
      if (color !== undefined) el.style.color = color;
    };
    const now = new Date();
    set('t', isNow ? `${psTime(hass, now)} now` : psFmtHour(hass, q, now));
    const iv = m.imp(q), ev = m.exp(q);
    set('i', Number.isFinite(iv) ? `${iv.toFixed(1)} ${unit}` : '—');
    set('e', Number.isFinite(ev) ? `${ev.toFixed(1)} ${unit}` : '—');
    const value = m.exportValue(q);
    set('v', Number.isFinite(value) ? `${value.toFixed(1)} ${unit}` : '—');
    const a = isNow ? m.act(q + 0.01) : m.cellAct(q + 0.01);
    set('a', a ? PS_ACT[a][0] : '—', a && a !== 'hold' ? `var(${PS_ACT[a][1]})` : 'var(--fg)');
    const sv = m.soc(isNow ? m.nowH : q);
    set('s', Number.isFinite(sv) ? `${Math.round(sv)}%${q > m.nowH && !isNow ? ' planned' : ''}` : '—');
    const c = m.car(q + 0.01);
    set('c', Number.isFinite(c) ? (c ? `${c.toFixed(1)} kW` : 'None') : '—');
    const g = this.querySelector('[data-scrub]'), geo = this._geo;
    if (!g || !geo) return;
    g.style.display = isNow ? 'none' : '';
    if (isNow) return;
    const cx = geo.x(tt);
    const l = g.querySelector('[data-l]'), p = g.querySelector('[data-p]'), s = g.querySelector('[data-s]');
    l.setAttribute('x1', cx); l.setAttribute('x2', cx);
    p.setAttribute('cx', cx); p.setAttribute('cy', Number.isFinite(iv) ? geo.yP(iv) : -20);
    s.setAttribute('cx', cx); s.setAttribute('cy', Number.isFinite(sv) ? geo.yS(sv) : -20);
  }
}

// ─── Tariff today ────────────────────────────────────────────────

class PsTariffCard extends PsCardBase {
  _signature() {
    const s = psState(this._hass, this.ents.tariff);
    const minute = Math.floor(Date.now() / 60_000);
    return `${super._signature()}|${this._hass?.config?.currency}|${s?.attributes?.last_sync}|${s?.attributes?.current_time}|${s?.state}|${minute}`;
  }

  _render() {
    const hass = this._hass;
    const attrs = psState(hass, this.ents.tariff)?.attributes || {};
    const all = Array.isArray(attrs.schedule) ? attrs.schedule : [];
    let slots = all.filter(s => !s.date_label || s.date_label === 'Today');
    if (!slots.length) slots = all.slice(0, 48);
    if (!slots.length) {
      this.innerHTML = '<p class="empty">No tariff has been synced yet.</p>';
      return;
    }
    const slotMin = s => { const [h, mm] = String(s.time || '0:0').split(':').map(Number); return h * 60 + (mm || 0); };
    slots = slots.slice().sort((a, b) => slotMin(a) - slotMin(b));
    const periods = [];
    slots.forEach((s, i) => {
      // TOU Schedule rows are in major currency units per kWh, even during spikes.
      const buy = Number(s.buy) * 100, sell = Number(s.sell) * 100;
      const start = slotMin(s);
      const end = i + 1 < slots.length ? slotMin(slots[i + 1]) : 24 * 60;
      const last = periods[periods.length - 1];
      if (last && Math.abs(last.buy - buy) < 0.01 && Math.abs(last.sell - sell) < 0.01 && last.end === start) last.end = end;
      else periods.push({ buy, sell, start, end });
    });
    // Join a period that runs past midnight back onto the morning one.
    if (periods.length > 2) {
      const first = periods[0], last = periods[periods.length - 1];
      if (first.start === 0 && last.end === 1440 && Math.abs(first.buy - last.buy) < 0.01 && Math.abs(first.sell - last.sell) < 0.01) {
        last.wrapEnd = first.end;
      }
    }
    const buys = periods.map(p => p.buy);
    const maxBuy = Math.max(...buys), minBuy = Math.min(...buys);
    const nameMap = {};
    // AGL reward periods can share an import price with ordinary periods.
    const rateKey = p => `${Number(p.buy).toFixed(2)}|${Number(p.sell).toFixed(2)}`;
    (attrs.tou_schedule || []).forEach(p => { nameMap[rateKey(p)] = p.period; });
    const pretty = raw => String(raw).replace(/_/g, ' ').toLowerCase().replace(/^\w/, c => c.toUpperCase());
    const label = p => {
      if (p.buy <= 0.001) return ['Free', '--green', 1];
      const named = nameMap[rateKey(p)];
      if (p.buy === maxBuy && maxBuy > minBuy) return [named ? pretty(named) : 'Peak', '--red', 1];
      if (p.buy === minBuy && maxBuy > minBuy) return [named ? pretty(named) : 'Off-peak', '--green', 0.8];
      return [named ? pretty(named) : 'Shoulder', '--cyan', 0.45];
    };
    const now = new Date();
    // Slot labels and current_time are wall-clock values from the same HA sensor.
    const nowMin = /^([01]\d|2[0-3]):[0-5]\d$/.test(attrs.current_time)
      ? slotMin({time: attrs.current_time})
      : now.getHours() * 60 + now.getMinutes();
    const use12h = psUse12h(hass);
    const wallClock = new Intl.DateTimeFormat(hass?.locale?.language || undefined, {
      timeZone: 'UTC', hour: use12h ? 'numeric' : '2-digit', minute: '2-digit',
      ...(use12h ? {hour12: true} : {hourCycle: 'h23'}),
    });
    const hm = mins => wallClock.format(new Date(Date.UTC(2000, 0, 1, 0, mins)));
    const ribbon = periods.map(p => {
      const [, c, op] = label(p);
      return `<span style="position:absolute;left:${(p.start / 1440 * 100).toFixed(4)}%;width:${((p.end - p.start) / 1440 * 100).toFixed(4)}%;height:100%;--c:var(${c});opacity:${op}"></span>`;
    }).join('');
    const unit = psMinorUnit(hass);
    const shown = periods.filter((p, i) => !(i === 0 && periods[periods.length - 1].wrapEnd === p.end));
    const rowsHtml = shown.map(p => {
      const [name, c] = label(p);
      const isNow = (nowMin >= p.start && nowMin < p.end) || (p.wrapEnd && nowMin < p.wrapEnd);
      const endMin = p.wrapEnd ?? p.end;
      const left = isNow ? ((p.wrapEnd && nowMin < p.wrapEnd ? p.wrapEnd : p.end) - nowMin) : 0;
      const range = `${hm(p.start)}–${endMin === 1440 ? hm(0) : hm(endMin)}`;
      return `<div class="prow ${isNow ? 'now' : ''}"><i style="--c:var(${c})"></i><span class="n"><b>${psEsc(name)}${isNow ? ', now' : ''}</b><span>${psEsc(range)}${isNow ? `, ends in ${psDuration(left)}` : ''}</span></span><span class="i">${p.buy.toFixed(1)}</span><span class="e">${p.sell.toFixed(1)}</span></div>`;
    }).join('');
    const quotaNotes = [
      ['import', 'Free import'],
      ['export', 'Premium export'],
    ].map(([direction, name]) => {
      const window = attrs.unavailable_quota_windows?.[direction];
      if (!window?.start || !window?.end) return '';
      const status = window.reason === 'exhausted'
        ? "today’s allowance is used up"
        : 'remaining allowance could not be verified';
      return `<p class="hint">${name} (${psEsc(window.start)}–${psEsc(window.end)}) · ${status}.</p>`;
    }).join('');
    this.innerHTML = `
      <div class="tou-ribbon" aria-hidden="true">${ribbon}<i class="now-tick" style="left:calc(${(nowMin / 1440 * 100).toFixed(2)}% - 1px)"></i></div>
      <div class="tou-axis" aria-hidden="true"><span>00</span><span>06</span><span>12</span><span>18</span><span>24</span></div>
      <div>
        <div class="prow phead"><span></span><span>Period</span><span>Import</span><span>Export</span></div>
        ${rowsHtml}
      </div>
      <p class="hint">Prices in ${psEsc(unit)}/kWh.</p>
      ${quotaNotes}`;
    this.innerHTML += psExportOfferHtml(hass, psExportOffer(hass, this.ents));
  }
}

// ─── Prices today ────────────────────────────────────────────────

class PsPricesCard extends PsCardBase {
  constructor() { super(); this._wantsResize = true; this._hist = {}; this._histAt = 0; }

  _signature() {
    return `${super._signature()}#${this._histAt}|${psApiPeek('power_sync/optimization')?.last_optimization}`;
  }

  _render() {
    const hass = this._hass, en = this.ents;
    this._api('power_sync/optimization');
    if (Date.now() - this._histAt > PS_HISTORY_TTL_MS) {
      this._histAt = Date.now();
      const now = new Date();
      psHistory(hass, [en.importPrice, en.exportPrice], new Date(now.getFullYear(), now.getMonth(), now.getDate()))
        .then(h => { this._hist = h; this._histAt = Date.now(); this._invalidate(); });
    }
    const unit = psMinorUnit(hass);
    const imp = psMinor(hass, en.importPrice), exp = psMinor(hass, en.exportPrice);
    this.innerHTML = `
      <div class="stat-grid">
        <div class="stat"><span class="k">Import now</span><span class="v" style="color:var(--cyan)">${psFix(imp)}<small>${unit}/kWh</small></span></div>
        ${en.exportPrice ? `<div class="stat"><span class="k">Export now</span><span class="v" style="color:var(--red)">${psFix(exp)}<small>${unit}/kWh</small></span></div>` : ''}
      </div>
      <svg class="chart" role="img" aria-label="Import and export prices today"></svg>
      <div class="legend"><span><i class="line" style="--c:var(--cyan)"></i>Import</span>${en.exportPrice ? '<span><i class="dash" style="--c:var(--red)"></i>Export</span>' : ''}<span>Solid before now, planned after</span></div>`;
  }

  _draw() {
    const svg = this.querySelector('svg.chart');
    if (!svg) return;
    const hass = this._hass, en = this.ents, now = new Date();
    const scale = id => (/c\/|p\/|cent|pence/.test(String(psState(hass, id)?.attributes?.unit_of_measurement || '').toLowerCase()) ? 1 : 100);
    const { rows } = psSchedule(psApiPeek('power_sync/optimization'));
    const series = (id, key) => {
      const pts = (this._hist[id] || []).map(([t, v]) => [psHoursFromMidnight(new Date(t), now), v * scale(id)]).filter(p => p[0] >= 0);
      const nowH = psHoursFromMidnight(now, now);
      const live = psMinor(hass, id);
      if (Number.isFinite(live)) pts.push([nowH, live]);
      for (const r of rows) {
        const h = psHoursFromMidnight(new Date(r.t), now);
        if (h > nowH && h <= 24 && Number.isFinite(r[key])) pts.push([h, r[key]]);
      }
      if (pts.length) pts.push([24, pts[pts.length - 1][1]]);
      return pts;
    };
    const ip = series(en.importPrice, 'imp');
    const ep = en.exportPrice ? series(en.exportPrice, 'exp') : [];
    const vals = [...ip, ...ep].map(p => p[1]);
    const y1 = psNiceMax(vals, 20);
    const y0 = Math.min(0, ...vals.filter(Number.isFinite));
    const u = psMinorUnit(hass);
    psChart(svg, {
      unit: `${u}/kWh`,
      x0: 0, x1: 24, y0: y0 < 0 ? y0 * 1.1 : -y1 * 0.03, y1, yTicks: psTicks(Math.min(0, y0), y1, 3), yFmt: v => `${v}${u}`,
      tooltipTime: h => psWhen(hass, new Date(now.getFullYear(), now.getMonth(), now.getDate(), 0, h * 60)),
      xFmt: h => String(h).padStart(2, '0'), now: psHoursFromMidnight(now, now),
      series: [
        { name: 'Import', pts: ip, c: '--cyan', step: true, fill: '--cyan', fillOp: 0.12 },
        { name: 'Export', pts: ep, c: '--red', step: true, dash: '4 3', w: 1.25 },
      ],
    });
  }
}

// ─── Today so far ────────────────────────────────────────────────

class PsTodayCard extends PsCardBase {
  constructor() { super(); this.addEventListener('click', e => this._onDetailClick(e)); }

  _signature() { return `${super._signature()}#${psApiPeek('power_sync/optimization')?.predicted_savings}`; }

  _render() {
    const hass = this._hass, en = this.ents;
    const data = this._api('power_sync/optimization');
    const money = id => psNum(hass, id);
    const kwh = id => psKwh(hass, id);
    const imported = kwh(en.gridImport), exported = kwh(en.gridExport);
    const stat = (k, v, s) => `<div class="stat"><span class="k">${psEsc(k)}</span><span class="v">${v}</span>${s ? `<span class="s">${psEsc(s)}</span>` : ''}</div>`;
    const unit = psMinorUnit(hass);
    const stats = [];
    if (en.importCost) stats.push(stat('Grid cost', psEsc(psMoney(hass, money(en.importCost))), Number.isFinite(imported) ? `${psFix(imported)} kWh imported` : ''));
    if (en.exportEarnings) stats.push(stat('Export earnings', psEsc(psMoney(hass, money(en.exportEarnings))), Number.isFinite(exported) ? (exported < 0.05 ? 'Nothing exported' : `${psFix(exported)} kWh exported`) : ''));
    if (en.avgCost) {
      // Convert by the sensor's unit, never by magnitude: a high major-unit
      // average (for example a misconfigured supply charge) must stay visible.
      const avgMinor = psMinor(hass, en.avgCost);
      const mtdMinor = psMinor(hass, en.mtdAvgCost);
      const incomplete = id => psState(hass, id)?.attributes?.home_load_coverage === 'partial';
      const avgNote = !Number.isFinite(avgMinor) && incomplete(en.avgCost)
        ? 'Home usage data incomplete today' : 'Net cost per kWh used at home';
      const mtdNote = Number.isFinite(mtdMinor) ? ` · Month to date ${mtdMinor.toFixed(1)} ${unit}`
        : (incomplete(en.mtdAvgCost) ? ' · Month to date: home usage data incomplete' : '');
      stats.push(stat('Average net energy cost', `${psFix(avgMinor)}<small>${unit}/kWh</small>`, `${avgNote}${mtdNote}`));
    }
    if (en.netCost) {
      const attrs = psState(hass, en.netCost)?.attributes || {};
      const supply = Number(attrs.supply_charge ?? attrs.daily_supply_charge);
      stats.push(stat('Net cost today', psEsc(psMoney(hass, money(en.netCost))), Number.isFinite(supply) ? `With ${psMoney(hass, supply)} supply charge` : 'Includes supply charge'));
    }
    const savings = Number(data?.predicted_savings);
    const kvRows = [
      ['Home used', en.load, 'home'], ['EV charged', en.evCharge], ['Battery charged', en.batteryCharge, 'battery'], ['Battery discharged', en.batteryDischarge, 'battery'],
      ['Grid imported', en.gridImport, 'grid'], ['Grid exported', en.gridExport, 'grid'], ['Solar generated', en.solar, 'solar'],
    ].filter(([, id]) => psState(hass, id));
    // Rows with a power sensor open the same detail as the Right now tiles.
    const energyRow = ([k, id, m]) => {
      const metric = this._detailMetric(m), value = `${psFix(kwh(id))} kWh`;
      return metric
        ? `<dt><button type="button" class="more" data-detail="${metric}" aria-label="${psEsc(`${k} ${value}. Show ${metric} history`)}">${psEsc(k)}<span class="chev" aria-hidden="true">›</span></button></dt><dd data-detail="${metric}">${value}</dd>`
        : `<dt>${psEsc(k)}</dt><dd>${value}</dd>`;
    };
    const extra = (this._config.extraRows || []).filter(r => psState(hass, r.entity));
    this.innerHTML = `
      ${stats.length ? `<div class="stat-grid">${stats.join('')}</div>` : ''}
      ${Number.isFinite(savings) && savings > 0 ? `<div class="callout green"><b>Saving ${psEsc(psMoney(hass, savings))} with the battery today</b><span>Compared with the same day without a battery, as the optimizer estimates it.</span></div>` : ''}
      ${kvRows.length || extra.length ? `<dl class="kv">${kvRows.map(energyRow).join('')}${extra.map(r => `<dt>${psEsc(r.name)}</dt><dd class="txt">${psEsc(psFormatState(hass, r.entity, r.attribute))}</dd>`).join('')}</dl>` : ''}`;
  }
}

// ─── Energy since midnight ───────────────────────────────────────

class PsEnergyCard extends PsCardBase {
  constructor() {
    super();
    this._wantsResize = true; this._hist = {}; this._histAt = 0;
    this.addEventListener('click', e => this._onDetailClick(e));
  }

  _signature() { return String(this._histAt); }

  _render() {
    const en = this.ents;
    if (Date.now() - this._histAt > PS_HISTORY_TTL_MS) {
      this._histAt = Date.now();
      const now = new Date();
      psHistory(this._hass, [en.home, en.battery, en.grid, en.solar], new Date(now.getFullYear(), now.getMonth(), now.getDate()))
        .then(h => { this._hist = h; this._histAt = Date.now(); this._invalidate(); });
    }
    const key = (metric, color, label) => {
      const mark = `<i class="line" style="--c:var(${color})"></i>${label}`;
      return this._detailMetric(metric)
        ? `<button type="button" class="more" data-detail="${metric}" aria-label="${label}. Show ${metric} history">${mark}<span class="chev" aria-hidden="true">›</span></button>`
        : `<span>${mark}</span>`;
    };
    this.innerHTML = `
      <svg class="chart" style="height:190px" role="img" aria-label="Home, battery, grid and solar power since midnight"></svg>
      <div class="legend">
        ${en.home ? key('home', '--purple', 'Home') : ''}
        ${en.battery ? key('battery', '--green', 'Battery, charging above zero') : ''}
        ${en.grid ? key('grid', '--cyan', 'Grid') : ''}
        ${en.solar ? key('solar', '--yellow', 'Solar') : ''}
      </div>`;
  }

  _draw() {
    const svg = this.querySelector('svg.chart');
    if (!svg) return;
    const hass = this._hass, en = this.ents, now = new Date();
    const scale = id => (String(psState(hass, id)?.attributes?.unit_of_measurement || '').toLowerCase() === 'w' ? 0.001 : 1);
    // Downsample to 5-minute steps so long histories stay light.
    const pts = (id, sign = 1) => {
      const raw = this._hist[id] || [];
      const out = [];
      let lastBucket = -1;
      for (const [t, v] of raw) {
        const h = psHoursFromMidnight(new Date(t), now);
        if (h < 0) continue;
        const bucket = Math.floor(h * 12);
        if (bucket === lastBucket) out[out.length - 1] = [h, v * scale(id) * sign];
        else out.push([h, v * scale(id) * sign]);
        lastBucket = bucket;
      }
      const live = psKw(hass, id);
      if (Number.isFinite(live)) out.push([psHoursFromMidnight(now, now), live * sign]);
      return out;
    };
    const series = [
      en.solar ? { name: 'Solar', pts: pts(en.solar), c: '--yellow', w: 1.25 } : null,
      en.grid ? { name: 'Grid', pts: pts(en.grid), c: '--cyan' } : null,
      en.battery ? { name: 'Battery (charging +)', pts: pts(en.battery, -1), c: '--green', fill: '--green', fillOp: 0.1 } : null,
      en.home ? { name: 'Home', pts: pts(en.home), c: '--purple' } : null,
    ].filter(Boolean);
    const vals = series.flatMap(s => s.pts.map(p => p[1])).filter(Number.isFinite);
    const y1 = psNiceMax(vals, 2), y0 = -psNiceMax(vals.filter(v => v < 0).map(v => -v), 1);
    psChart(svg, {
      x0: 0, x1: 24, y0, y1, yTicks: psTicks(y0, y1, 4),
      tooltipTime: h => psWhen(hass, new Date(now.getFullYear(), now.getMonth(), now.getDate(), 0, h * 60)),
      xFmt: h => String(h).padStart(2, '0'), now: psHoursFromMidnight(now, now), series,
    });
  }
}

// ─── Forecast cards ──────────────────────────────────────────────

// Solar the panels are forecast to produce. The plan's own solar use
// (planned_forecast_values_kw) drops wherever the optimiser books spare solar
// as curtailment, which it can do whenever exporting pays nothing (a free
// import window with a full battery, for example). Add that curtailment back
// so the forecast doesn't appear to collapse at midday.
function psAvailableSolar(fs) {
  const planned = fs.planned_forecast_values_kw, curtailed = fs.curtailment_values_kw;
  if (Array.isArray(planned)) {
    return planned.map((v, i) => {
      const p = Number(v), c = Array.isArray(curtailed) ? Number(curtailed[i]) : 0;
      return Number.isFinite(p) && Number.isFinite(c) && c > 0 ? p + c : p;
    });
  }
  return Array.isArray(fs.solar_forecast_values_kw) ? fs.solar_forecast_values_kw.map(Number) : [];
}

function psForecastSeries(data) {
  const fs = data?.forecast_series;
  if (!fs || !Array.isArray(fs.timestamps)) return null;
  const t = fs.timestamps.map(ts => Date.parse(ts));
  return {
    t,
    interval: Number(fs.interval_minutes) || 30,
    solar: psAvailableSolar(fs),
    load: Array.isArray(fs.load_forecast_values_kw) ? fs.load_forecast_values_kw.map(Number) : [],
  };
}

class PsBatteryPlanCard extends PsCardBase {
  constructor() { super(); this._wantsResize = true; }

  _signature() { return String(psApiPeek('power_sync/optimization')?.last_optimization); }

  _render() {
    const data = this._api('power_sync/optimization');
    if (!data?.schedule?.timestamps?.length) {
      this.innerHTML = '<p class="empty">Waiting for the optimizer plan.</p>';
      return;
    }
    this.innerHTML = `
      <svg class="chart" style="height:180px" role="img" aria-label="Planned battery power for 48 hours"></svg>
      <div class="legend"><span><i style="--c:var(--green)"></i>Charging</span><span><i style="--c:var(--purple)"></i>Discharging</span></div>`;
  }

  _draw() {
    const svg = this.querySelector('svg.chart');
    if (!svg) return;
    const { rows, interval } = psSchedule(psApiPeek('power_sync/optimization'));
    const now = Date.now();
    // Bound the window by time, not row count: the plan interval varies
    // (5-minute LP plans vs 15/30-minute ones), so a fixed count of rows
    // covered only ~16 h of a 5-minute plan. Bucket to at least 15 minutes so
    // 48 h stays at <= 192 bars and each bar remains legible.
    const inWindow = rows.filter(r => r.t >= now - 30 * 60_000 && r.t < now + 48 * 3_600_000);
    const bucketMs = Math.max(15, interval) * 60_000;
    const shown = [];
    let bucket = null;
    inWindow.forEach(r => {
      const v = r.chargeKw > 0 ? r.chargeKw : -(r.dischargeKw || r.exportKw);
      const key = Math.floor(r.t / bucketMs);
      if (!bucket || bucket.key !== key) {
        bucket = { key, t: r.t, sum: 0, n: 0 };
        shown.push(bucket);
      }
      bucket.sum += Number.isFinite(v) ? v : 0;
      bucket.n += 1;
    });
    const vals = shown.map(b => b.sum / b.n);
    const y1 = psNiceMax(vals.filter(v => v > 0), 2), y0 = -psNiceMax(vals.filter(v => v < 0).map(v => -v), 2);
    const labels = [];
    shown.forEach((r, i) => {
      const d = new Date(r.t);
      if (i === 0) labels.push([0, psTime(this._hass, d), 'start']);
      else if (d.getHours() === 0 && d.getMinutes() === 0) labels.push([i, psWhen(this._hass, d)]);
    });
    psBars(svg, { times: shown.map(r => psWhen(this._hass, r.t)), vals, y0, y1, yTicks: psTicks(y0, y1, 3), pos: '--green', neg: '--purple', labels });
  }
}

class PsSolarLoadCard extends PsCardBase {
  constructor() { super(); this._wantsResize = true; }

  _signature() { return `${super._signature()}#${psApiPeek('power_sync/optimization')?.last_optimization}`; }

  // One card for the 48-hour solar and home load forecast: the load totals
  // that used to sit in a separate Load forecast card head the shared chart.
  _render() {
    const hass = this._hass, en = this.ents;
    const fs = psForecastSeries(this._api('power_sync/optimization'));
    const now = Date.now();
    const inPeak = i => fs.t[i] >= now - 3_600_000 && fs.t[i] <= now + 48 * 3_600_000;
    const peak = fs ? Math.max(0, ...fs.load.filter((v, i) => inPeak(i) && Number.isFinite(v))) : NaN;
    const solar24 = fs ? fs.solar.reduce((a, v, i) => (fs.t[i] >= now && fs.t[i] < now + 24 * 3_600_000 && Number.isFinite(v) ? a + v * fs.interval / 60 : a), 0) : NaN;
    const stat = (k, v, u, color) => `<div class="stat"><span class="k">${psEsc(k)}</span><span class="v"${color ? ` style="color:${color}"` : ''}>${v}<small>${u}</small></span></div>`;
    const stats = [
      en.todayRemaining ? stat('Home, rest of today', psFix(psKwh(hass, en.todayRemaining)), 'kWh') : '',
      en.tomorrow ? stat('Home, tomorrow', psFix(psKwh(hass, en.tomorrow)), 'kWh') : '',
      fs && peak > 0 ? stat('Peak home load', psFix(peak), 'kW') : '',
      fs ? stat('Solar, next 24 h', psFix(solar24), 'kWh', solar24 < 0.05 ? 'var(--muted)' : 'var(--yellow)') : '',
    ].join('');
    const solarAhead = fs ? fs.solar.filter((v, i) => fs.t[i] >= now && Number.isFinite(v)) : [];
    const noSolar = solarAhead.length > 0 && Math.max(...solarAhead) < 0.05;
    const away = psState(hass, en.away)?.state === 'on';
    this.innerHTML = `
      ${stats ? `<div class="stat-grid">${stats}</div>` : ''}
      ${fs ? `<svg class="chart" style="height:180px" role="img" aria-label="Solar and load forecast for 48 hours"></svg>
      <div class="legend"><span><i class="line" style="--c:var(--purple)"></i>Home load</span><span><i class="line" style="--c:var(--yellow)"></i>Solar</span></div>` : '<p class="empty">Waiting for the next forecast.</p>'}
      ${away ? '<div class="callout amber"><b>Away mode is on</b><span>The forecast assumes a lower home load.</span></div>' : ''}
      ${noSolar ? '<div class="callout amber"><b>No solar in the forecast</b><span>Check the inverter and the solar forecast source if you expected generation.</span></div>' : ''}`;
  }

  _draw() {
    const svg = this.querySelector('svg.chart');
    const fs = psForecastSeries(psApiPeek('power_sync/optimization'));
    if (!svg || !fs) return;
    const now = new Date(), nowH = psHoursFromMidnight(now, now);
    const toPts = arr => arr.map((v, i) => [psHoursFromMidnight(new Date(fs.t[i]), now), v]).filter(p => p[0] >= nowH - 0.5 && p[0] <= nowH + 48);
    const solar = toPts(fs.solar), load = toPts(fs.load);
    const y1 = psNiceMax([...solar, ...load].map(p => p[1]), 2);
    psChart(svg, {
      x0: nowH, x1: nowH + 48, y0: 0, y1, yTicks: psTicks(0, y1, 3), xFmt: h => psFmtHour(this._hass, h, now),
      tooltipTime: h => psWhen(this._hass, new Date(now.getFullYear(), now.getMonth(), now.getDate(), 0, h * 60)),
      series: [{ name: 'Solar', pts: solar, c: '--yellow', w: 2, fill: '--yellow', fillOp: 0.12 }, { name: 'Home load', pts: load, c: '--purple', step: true }],
    });
  }
}

// ─── Amber forecast accuracy ─────────────────────────────────────

const PS_FCACC_LEAD_KEY = 'power-sync-forecast-accuracy-lead-v1';
const PS_FCACC_ADVICE = {
  collecting: ['cyan', 'Still collecting', 'Advice appears after 2 days and at least 3 forecast spikes. Keep PowerSync running with normal prices.'],
  consider_confidence: ['amber', 'Most forecast spikes didn’t happen', 'Amber Forecast Confidence may suit you. It relies less on uncertain export spikes, but may export earlier and miss a later higher price.'],
  confidence_suits: ['green', 'Amber Forecast Confidence suits these results', 'Most forecast spikes didn’t happen, and the setting is on.'],
  keep_off: ['green', 'Most forecast spikes happened', 'Leave Amber Forecast Confidence off so the plan can hold energy for them.'],
  consider_off: ['amber', 'Most forecast spikes happened', 'Amber Forecast Confidence is on. Turning it off lets the plan hold energy for these spikes.'],
};

class PsForecastAccuracyCard extends PsCardBase {
  constructor() {
    super();
    this._wantsResize = true;
    this._lead = psStore(PS_FCACC_LEAD_KEY, '60') === '240' ? '240' : '60';
    this.addEventListener('click', e => {
      const btn = e.target?.closest?.('button[data-lead]');
      if (!btn || btn.dataset.lead === this._lead) return;
      this._lead = btn.dataset.lead === '240' ? '240' : '60';
      psStoreSet(PS_FCACC_LEAD_KEY, this._lead);
      this._invalidate();
    });
  }

  _signature() { return `${super._signature()}#${this._lead}`; }

  _render() {
    const hass = this._hass, en = this.ents;
    const attrs = psState(hass, en.accuracy)?.attributes || {};
    const lead = (attrs.leads || {})[this._lead] || {};
    const unit = psMinorUnit(hass);
    const baseline = Number(attrs.baseline_per_kwh);
    const switchState = psState(hass, en.confidence)?.state;
    const advice = PS_FCACC_ADVICE[lead.advice] || PS_FCACC_ADVICE.collecting;
    const n = v => (Number.isFinite(Number(v)) ? Number(v) : 0);
    const stat = (k, v, color, small = '') => `<div class="stat"><span class="k">${psEsc(k)}</span><span class="v"${color ? ` style="color:${color}"` : ''}>${v}${small ? `<small>${small}</small>` : ''}</span></div>`;
    const days = n(attrs.hours_tracked) / 24;
    const tracked = days >= 1 ? `${Math.floor(days)} day${Math.floor(days) === 1 ? '' : 's'}` : `${Math.round(n(attrs.hours_tracked))} h`;
    const hasPoints = Array.isArray(attrs.points) && attrs.points.length > 1;
    const hitRate = lead.hit_rate === null || lead.hit_rate === undefined || !Number.isFinite(Number(lead.hit_rate)) ? null : Number(lead.hit_rate);
    this.innerHTML = `
      <div class="seg" style="--n:2" role="group" aria-label="Forecast made">
        <button type="button" data-lead="60" aria-pressed="${this._lead === '60'}">1 h before</button>
        <button type="button" data-lead="240" aria-pressed="${this._lead === '240'}">4 h before</button>
      </div>
      <div class="stat-grid">
        ${stat('Forecast spikes', n(lead.predicted_spikes))}
        ${stat('Happened', n(lead.happened), 'var(--green)')}
        ${stat('Didn’t happen', n(lead.missed), 'var(--red)')}
        ${hitRate === null ? stat('Hit rate', '–') : stat('Hit rate', hitRate, '', '%')}
      </div>
      ${hasPoints ? '<svg class="chart" role="img" aria-label="Forecast and settled export prices for the last 48 hours"></svg>' : '<p class="empty">The chart fills in as forecast periods settle.</p>'}
      <div class="legend">
        <span><i class="line" style="--c:var(--red)"></i>Settled export price</span>
        <span><i class="dash" style="--c:var(--amber)"></i>Forecast ${this._lead === '240' ? '4 h' : '1 h'} before</span>
        <span><i style="--c:var(--green);width:8px;border-radius:50%"></i>Spike happened</span>
        <span><i style="--c:var(--red);width:8px;border-radius:50%"></i>Spike didn’t happen</span>
      </div>
      <div class="callout ${advice[0]}"><b>${psEsc(advice[1])}</b><span>${psEsc(advice[2])}</span></div>
      <p class="hint">Counts cover the last 7 days (${psEsc(tracked)} tracked so far). The chart shows the last 48 hours, with each forecast drawn at the time it predicted.${Number.isFinite(baseline) ? ` A spike is a forecast above ${psFix(baseline * 100)}${unit}/kWh, your usual export price plus a margin. It counts as happened when at least half of the forecast rise settled.` : ''}${switchState ? ` Amber Forecast Confidence is ${switchState === 'on' ? 'on' : 'off'} in Optimiser settings.` : ''}</p>`;
  }

  _draw() {
    const svg = this.querySelector('svg.chart');
    if (!svg) return;
    const hass = this._hass, attrs = psState(hass, this.ents.accuracy)?.attributes || {};
    const now = new Date(), nowH = psHoursFromMidnight(now, now);
    const field = `f${this._lead}`;
    const points = Array.isArray(attrs.points) ? attrs.points : [];
    // Each value covers a 30-minute period; plot it at the period's middle.
    const at = t => psHoursFromMidnight(new Date(Date.parse(t) + 15 * 60_000), now);
    const toPts = key => points.filter(p => Number.isFinite(Number(p[key]))).map(p => [at(p.t), Number(p[key]) * 100]);
    const actual = toPts('actual'), forecast = toPts(field);
    const marks = (attrs.events || []).filter(e => String(e.lead_minutes) === this._lead).map(e => ({
      x: (psHoursFromMidnight(new Date(e.start), now) + psHoursFromMidnight(new Date(e.end), now)) / 2,
      y: Number(e.forecast_peak_per_kwh) * 100,
      c: e.happened ? '--green' : '--red',
      title: `${psWhen(hass, new Date(e.start))}: forecast ${psFix(Number(e.forecast_peak_per_kwh) * 100)}, settled ${psFix(Number(e.actual_peak_per_kwh) * 100)}`,
    }));
    const vals = [...actual, ...forecast].map(p => p[1]).concat(marks.map(m => m.y));
    const y1 = psNiceMax(vals, 20);
    const lo = Math.min(0, ...vals.filter(Number.isFinite));
    const u = psMinorUnit(hass);
    psChart(svg, {
      unit: `${u}/kWh`,
      x0: nowH - 48, x1: nowH, y0: lo < 0 ? lo * 1.1 : -y1 * 0.03, y1, yTicks: psTicks(Math.min(0, lo), y1, 3), yFmt: v => `${v}${u}`,
      xFmt: h => psFmtHour(hass, h, now),
      tooltipTime: h => psWhen(hass, new Date(now.getFullYear(), now.getMonth(), now.getDate(), 0, h * 60)),
      series: [
        { name: 'Settled', pts: actual, c: '--red', w: 1.75 },
        { name: 'Forecast', pts: forecast, c: '--amber', dash: '4 3', w: 1.5 },
      ],
      marks,
    });
  }
}

// ─── Registration ────────────────────────────────────────────────

const PS_ELEMENTS = {
  'power-sync-board': PowerSyncBoard,
  'ps-kv-card': PsKvCard,
  'ps-settings-card': PsSettingsCard,
  'ps-optimizer-card': PsOptimizerCard,
  'ps-settings-dialog': PsSettingsDialog,
  'ps-missing-cards': PsMissingCards,
  'ps-now-card': PsNowCard,
  'ps-detail-dialog': PsDetailDialog,
  'ps-controls-card': PsControlsCard,
  'ps-inverter-controls-card': PsInverterControlsCard,
  'ps-curtailment-card': PsCurtailmentCard,
  'ps-plan-card': PsPlanCard,
  'ps-tariff-card': PsTariffCard,
  'ps-prices-card': PsPricesCard,
  'ps-today-card': PsTodayCard,
  'ps-energy-card': PsEnergyCard,
  'ps-battery-plan-card': PsBatteryPlanCard,
  'ps-solar-load-card': PsSolarLoadCard,
  'ps-forecast-accuracy-card': PsForecastAccuracyCard,
};
for (const [tag, cls] of Object.entries(PS_ELEMENTS)) {
  if (!customElements.get(tag)) customElements.define(tag, cls);
}

export { PS_DEFAULT_LAYOUT, psSchedule, psWindows, psActionKey };
