if (typeof document !== 'undefined') import('./power-sync-referrals.js').catch(() => {});
/**
 * PowerSync Dynamic Dashboard Strategy
 *
 * A Lovelace strategy that dynamically generates dashboard cards based on
 * which power_sync entities actually exist in the HA instance.
 *
 * Usage in dashboard YAML:
 *   strategy:
 *     type: custom:power-sync-strategy
 *   views: []
 *
 * Optional config:
 *   strategy:
 *     type: custom:power-sync-strategy
 *     entity_prefix: "power_sync"   # override entity prefix (default: auto-detect)
 */

// ─── PowerSyncChart Custom Element ──────────────────────────────
// Self-contained SVG chart that reads data from HA entity attributes.
// Native responsive chart card for history, forecast, and TOU schedule data.

const OPTIMIZER_POWER_AXIS_EXPONENT = 0.7;
const BATTERY_WINDOW_MERGE_GAP_MINUTES = 15;
const CHART_TOOLTIP_EDGE_INSET_PX = 8;
const AI_SUMMARY_CLIENT_TIMEOUT_MS = 35_000;

// Chart tooltips are centred on their `left` (translate(-50%, ...)) and are
// clipped by a container with overflow:hidden, so the clamp must use half the
// tooltip's *measured* width.  A hard-coded constant pushed the right-aligned
// value column outside the chart whenever the rendered tooltip was wider than
// twice that constant, which any long row label causes.
function _clampTooltipLeft(cssX, availableWidth, tooltipWidth, inset = CHART_TOOLTIP_EDGE_INSET_PX) {
  const width = Number.isFinite(availableWidth) && availableWidth > 0 ? availableWidth : 0;
  const measured = Number.isFinite(tooltipWidth) && tooltipWidth > 0 ? tooltipWidth : 0;
  const halfW = measured / 2 + inset;
  // A tooltip wider than its chart cannot fit either edge; centre it instead
  // of producing an inverted min/max clamp.
  const minLeft = Math.min(halfW, width / 2);
  const maxLeft = Math.max(width - halfW, width / 2);
  const anchor = Number.isFinite(cssX) ? cssX : minLeft;
  return Math.min(Math.max(anchor, minLeft), maxLeft);
}

class PowerSyncChart extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: 'open' });
    this._config = null;
    this._hass = null;
    this._resizeObserver = null;
    this._renderQueued = false;
    this._historyCache = new Map();
    this._historyRequestKey = null;
    this._hiddenSeries = new Set();
    this._initializedSeries = new Set();
    this._lastRenderSignature = '';
  }

  setConfig(config) {
    this._config = config;
    this._historyCache.clear();
    this._historyRequestKey = null;
    this._lastRenderSignature = '';
    const validKeys = new Set((config.series || []).map((series, index) => this._seriesKey(series, index)));
    for (const key of Array.from(this._hiddenSeries)) {
      if (!validKeys.has(key)) this._hiddenSeries.delete(key);
    }
    for (const key of Array.from(this._initializedSeries)) {
      if (!validKeys.has(key)) this._initializedSeries.delete(key);
    }
    for (const [index, series] of (config.series || []).entries()) {
      const key = this._seriesKey(series, index);
      if (!this._initializedSeries.has(key) && series.hiddenByDefault) this._hiddenSeries.add(key);
      this._initializedSeries.add(key);
    }
    this._scheduleRender();
  }

  set hass(hass) {
    this._hass = hass;
    this._scheduleRenderIfChanged();
  }

  getCardSize() {
    return 4;
  }

  connectedCallback() {
    if (!this._resizeObserver && 'ResizeObserver' in window) {
      this._resizeObserver = new ResizeObserver(() => this._scheduleRenderIfChanged());
      this._resizeObserver.observe(this);
    }
    this._scheduleRender();
  }

  disconnectedCallback() {
    if (this._resizeObserver) {
      this._resizeObserver.disconnect();
      this._resizeObserver = null;
    }
  }

  _scheduleRender() {
    if (this._renderQueued) return;
    this._renderQueued = true;
    requestAnimationFrame(() => {
      this._renderQueued = false;
      this._render();
    });
  }

  _scheduleRenderIfChanged() {
    const signature = this._renderSignature();
    if (signature !== this._lastRenderSignature) {
      this._scheduleRender();
    }
  }

  _renderSignature() {
    if (!this._config || !this._hass) return '';
    const config = this._config;
    const mode = config.mode || 'forecast';
    const width = this.getBoundingClientRect().width || Number(config.width) || 0;
    const compact = width < 520 ? 'compact' : 'wide';
    const intervalMs = Math.max(60000, Number(config.intervalMinutes || 5) * 60000);
    const clockBucket = mode === 'forecast'
      ? Math.floor(Date.now() / intervalMs)
      : Math.floor(Date.now() / 300000);
    const series = (config.series || []).map((seriesConfig, index) => ({
      key: this._seriesKey(seriesConfig, index),
      entity: seriesConfig.entity,
      attribute: seriesConfig.attribute,
      fallbackAttribute: seriesConfig.fallbackAttribute,
      dataKey: seriesConfig.key,
      name: seriesConfig.name,
      color: seriesConfig.color,
      fill: !!seriesConfig.fill,
      strokeWidth: seriesConfig.strokeWidth,
      strokeDasharray: seriesConfig.strokeDasharray,
      axis: seriesConfig.axis,
      minValue: seriesConfig.minValue,
      maxValue: seriesConfig.maxValue,
      hiddenByDefault: seriesConfig.hiddenByDefault,
      state: this._chartEntitySignature(mode, seriesConfig, config),
      cache: mode === 'history' ? this._historyCacheSignature(seriesConfig.entity) : undefined,
    }));
    const bands = (config.bands || []).map((band, index) => ({
      key: band.key || `band_${index}`,
      entity: band.entity,
      lowerAttribute: band.lowerAttribute,
      lowerFallbackAttribute: band.lowerFallbackAttribute,
      deltaAttribute: band.deltaAttribute,
      name: band.name,
      color: band.color,
      state: this._stateSignature(band.entity, [
        band.lowerAttribute,
        band.lowerFallbackAttribute,
        band.deltaAttribute,
      ].filter(Boolean)),
    }));

    return JSON.stringify({
      mode,
      clockBucket,
      compact,
      title: config.title,
      description: config.description,
      recordedHistory: config.recordedHistory,
      height: config.height,
      width: config.width,
      yUnit: config.yUnit,
      yUnitCompact: config.yUnitCompact,
      yMultiplier: config.yMultiplier,
      yMin: config.yMin,
      yMax: config.yMax,
      rightYUnit: config.rightYUnit,
      rightYUnitCompact: config.rightYUnitCompact,
      rightYMultiplier: config.rightYMultiplier,
      pricePrecision: config.pricePrecision,
      rightYMin: config.rightYMin,
      rightYMax: config.rightYMax,
      priceYUnit: config.priceYUnit,
      priceTickUnit: config.priceTickUnit,
      timeZone: this._hass?.config?.time_zone,
      priceYMultiplier: config.priceYMultiplier,
      zeroBaseline: config.zeroBaseline,
      hideZeroTickLabel: config.hideZeroTickLabel,
      stepLine: config.stepLine,
      historyHours: config.historyHours,
      historyRange: config.historyRange,
      entity: mode === 'tou' ? this._touEntitySignature(config) : undefined,
      hiddenSeries: Array.from(this._hiddenSeries).sort(),
      series,
      bands,
    });
  }

  _chartEntitySignature(mode, seriesConfig, config) {
    if (mode === 'forecast') {
      return this._stateSignature(seriesConfig.entity, [
        seriesConfig.attribute || 'forecast_values_kw',
        seriesConfig.fallbackAttribute,
      ].filter(Boolean));
    }
    if (mode === 'history') {
      return this._stateSignature(seriesConfig.entity);
    }
    if (mode === 'tou') {
      return this._touEntitySignature(config);
    }
    return '';
  }

  _touEntitySignature(config) {
    const keys = (config.series || [])
      .map(seriesConfig => seriesConfig.key)
      .filter(Boolean)
      .flatMap(key => [`${key}_price`]);
    return this._stateSignature(config.entity, ['schedule', 'tou_schedule', ...keys]);
  }

  _stateSignature(entityId, attributeNames = []) {
    if (!entityId) return '';
    const state = this._hass?.states?.[entityId];
    if (!state) return `${entityId}:missing`;
    const attrs = attributeNames.map(name => state.attributes?.[name]);
    return JSON.stringify([entityId, state.state, state.last_updated, state.last_changed, ...attrs]);
  }

  _historyCacheSignature(entityId) {
    const points = this._historyCache.get(entityId) || [];
    if (!points.length) return `${entityId || ''}:empty`;
    const first = points[0];
    const last = points[points.length - 1];
    return JSON.stringify([entityId, points.length, first?.[0], first?.[1], last?.[0], last?.[1]]);
  }

  _render() {
    if (!this._config || !this._hass) return;
    this._lastRenderSignature = this._renderSignature();

    const config = this._config;
    const hass = this._hass;
    const mode = config.mode || 'forecast';
    if (mode === 'history') {
      this._loadHistoryData(config, hass);
    }

    let allSeries;
    if (mode === 'tou') {
      allSeries = this._getTouData(config, hass);
    } else if (mode === 'history') {
      allSeries = this._getHistoryData(config, hass);
    } else {
      allSeries = this._getForecastData(config, hass);
    }
    const activeBands = mode === 'forecast'
      ? this._getForecastBands(config, hass)
      : [];

    allSeries = allSeries.map((series, index) => ({
      ...series,
      _key: this._seriesKey(series, index),
      hidden: this._hiddenSeries.has(this._seriesKey(series, index)),
    }));
    const visibleSeries = allSeries.filter((series) => !series.hidden);
    const chartSeries = visibleSeries;
    const rightAxisSeries = chartSeries.filter((series) => series.axis === 'right');
    const priceAxisSeries = chartSeries.filter((series) => series.axis === 'price');
    const primaryAxisSeries = chartSeries.filter((series) => series.axis !== 'right' && series.axis !== 'price');
    const hasPriceAxis = priceAxisSeries.some((series) => series.data.length > 0);
    const hasRightAxis = rightAxisSeries.some((series) => series.data.length > 0);

    const box = this.getBoundingClientRect();
    const W = Math.max(320, Math.round(box.width || config.width || 640));
    const compact = W < 520;
    const H = Math.max(190, Math.round(config.height || (compact ? 220 : 250)));
    const yUnit = String(config.yUnit || '');
    const needsWideYAxis = /\/kWh$/i.test(yUnit) || yUnit.length >= 5;
    const needsExtraWidePriceYAxis = needsWideYAxis && config.pricePrecision === true;
    const rightYUnit = String(config.rightYUnit || '');
    const needsWideRightYAxis = /\/kWh$/i.test(rightYUnit) || rightYUnit.length >= 5;
    const pad = {
      top: 16,
      right: hasRightAxis
        ? (needsWideRightYAxis ? (compact ? 68 : 82) : (compact ? 48 : 56))
        : (compact ? 12 : 20),
      bottom: compact ? 34 : 42,
      left: needsWideYAxis
        ? (needsExtraWidePriceYAxis ? (compact ? 86 : 104) : (compact ? 68 : 82))
        : (compact ? 42 : 56),
    };
    const rightAxisSpace = hasRightAxis ? pad.right : 0;
    if (hasPriceAxis) pad.right = rightAxisSpace + (compact ? 80 : 96);
    const chartW = W - pad.left - pad.right;
    const chartH = H - pad.top - pad.bottom;

    let xMin = Infinity, xMax = -Infinity;
    const fixedWindow = mode === 'history' ? this._historyWindow(config) : null;
    if (fixedWindow) {
      xMin = fixedWindow.startMs;
      xMax = fixedWindow.endMs;
    }
    for (const s of chartSeries) {
      for (const [t] of s.data) {
        if (!fixedWindow && t < xMin) xMin = t;
        if (!fixedWindow && t > xMax) xMax = t;
      }
    }
    for (const band of activeBands) {
      for (const segment of band.segments) {
        for (const point of segment) {
          if (!fixedWindow && point.t < xMin) xMin = point.t;
          if (!fixedWindow && point.t > xMax) xMax = point.t;
        }
      }
    }
    if (!isFinite(xMin) || !isFinite(xMax) || xMin === xMax) {
      xMin = Date.now();
      xMax = xMin + 3600000;
    }

    const configuredYMultiplier = Number(config.yMultiplier ?? 1);
    const yMultiplier = Number.isFinite(configuredYMultiplier) && configuredYMultiplier !== 0
      ? configuredYMultiplier
      : 1;
    const configuredRightYMultiplier = Number(config.rightYMultiplier ?? 1);
    const rightYMultiplier = Number.isFinite(configuredRightYMultiplier) && configuredRightYMultiplier !== 0
      ? configuredRightYMultiplier
      : 1;
    let rawMin = Infinity, rawMax = -Infinity;
    for (const s of primaryAxisSeries) {
      for (const [, v] of s.data) {
        const scaled = v * yMultiplier;
        if (scaled < rawMin) rawMin = scaled;
        if (scaled > rawMax) rawMax = scaled;
      }
    }
    for (const band of activeBands) {
      for (const segment of band.segments) {
        for (const point of segment) {
          const scaled = point.upper * yMultiplier;
          if (scaled < rawMin) rawMin = scaled;
          if (scaled > rawMax) rawMax = scaled;
        }
      }
    }
    if (!isFinite(rawMin)) { rawMin = 0; rawMax = 1; }
    if (rawMin === rawMax) { rawMin -= 1; rawMax += 1; }

    const dataRange = rawMax - rawMin;
    rawMin -= dataRange * 0.08;
    rawMax += dataRange * 0.08;
    if (config.zeroBaseline || rawMin < 0) {
      rawMin = Math.min(rawMin, 0);
      rawMax = Math.max(rawMax, 0);
    }

    if (config.yMin !== undefined) rawMin = config.yMin * yMultiplier;
    if (config.yMax !== undefined) rawMax = config.yMax * yMultiplier;

    let rightRawMin = Infinity, rightRawMax = -Infinity;
    for (const s of rightAxisSeries) {
      for (const [, v] of s.data) {
        const scaled = v * rightYMultiplier;
        if (scaled < rightRawMin) rightRawMin = scaled;
        if (scaled > rightRawMax) rightRawMax = scaled;
      }
    }
    if (!isFinite(rightRawMin)) { rightRawMin = 0; rightRawMax = 1; }
    if (rightRawMin === rightRawMax) { rightRawMin -= 1; rightRawMax += 1; }

    const rightDataRange = rightRawMax - rightRawMin;
    rightRawMin -= rightDataRange * 0.08;
    rightRawMax += rightDataRange * 0.08;
    if (config.rightYMin !== undefined) rightRawMin = config.rightYMin * rightYMultiplier;
    if (config.rightYMax !== undefined) rightRawMax = config.rightYMax * rightYMultiplier;

    const niceStep = this._niceStep((rawMax - rawMin) / (compact ? 4 : 5));
    const yMin = Math.floor(rawMin / niceStep) * niceStep;
    const yMax = Math.ceil(rawMax / niceStep) * niceStep;
    const ticks = [];
    for (let v = yMin; v <= yMax + niceStep * 0.01; v += niceStep) {
      ticks.push(Math.round(v * 1000) / 1000);
    }
    if (ticks.length > 20) ticks.length = 20;

    const rightNiceStep = this._niceStep((rightRawMax - rightRawMin) / (compact ? 4 : 5));
    const rightYMin = Math.floor(rightRawMin / rightNiceStep) * rightNiceStep;
    const rightYMax = Math.ceil(rightRawMax / rightNiceStep) * rightNiceStep;
    const rightTicks = [];
    for (let v = rightYMin; v <= rightYMax + rightNiceStep * 0.01; v += rightNiceStep) {
      rightTicks.push(Math.round(v * 1000) / 1000);
    }
    if (rightTicks.length > 20) rightTicks.length = 20;

    const priceYMultiplier = Number(config.priceYMultiplier) || 1;
    const priceValues = priceAxisSeries.flatMap(series => series.data.map(([, v]) => v * priceYMultiplier));
    const priceMin = Math.min(0, ...priceValues);
    const priceMax = Math.max(0, ...priceValues);
    const priceStep = this._niceStep((priceMax - priceMin || 1) / (compact ? 4 : 5));
    const priceYMin = Math.floor(priceMin / priceStep) * priceStep;
    const priceYMax = Math.max(priceYMin + priceStep, Math.ceil(priceMax / priceStep) * priceStep);
    const priceYScale = v => pad.top + chartH - ((v - priceYMin) / (priceYMax - priceYMin)) * chartH;

    const xScale = (t) => pad.left + ((t - xMin) / (xMax - xMin)) * chartW;
    const yScale = (v) => pad.top + chartH - ((v - yMin) / (yMax - yMin)) * chartH;
    const rightYScale = (v) => pad.top + chartH - ((v - rightYMin) / (rightYMax - rightYMin)) * chartH;

    let svg = `<defs>
      <pattern id="ps-curtailment-hatch" width="8" height="8" patternUnits="userSpaceOnUse" patternTransform="rotate(35)">
        <line x1="0" y1="0" x2="0" y2="8" stroke="var(--secondary-text-color, #777)" stroke-width="2" opacity="0.35"/>
      </pattern>
    </defs>`;

    for (const tick of ticks) {
      const y = yScale(tick);
      const isZero = Math.abs(tick) < 0.0001;
      svg += `<line x1="${pad.left}" y1="${y}" x2="${W - pad.right}" y2="${y}" stroke="${isZero ? 'var(--primary-text-color, #333)' : 'var(--divider-color, #e0e0e0)'}" stroke-width="${isZero ? 0.9 : 0.45}" stroke-dasharray="${isZero ? '0' : '4,3'}" opacity="${isZero ? 0.35 : 0.65}"/>`;
      const unit = config.yUnit || '';
      const compactUnit = config.yUnitCompact || ['c', 'p', 'ct', 'c/kWh', 'p/kWh', 'ct/kWh'].includes(unit);
      const label = this._formatValue(tick, unit, compactUnit, config.pricePrecision);
      if (!(config.hideZeroTickLabel && isZero)) {
        svg += `<text x="${pad.left - 6}" y="${y + 4}" text-anchor="end" font-size="${compact ? 10 : 11}" fill="var(--secondary-text-color, #888)">${this._escSvg(label)}</text>`;
      }
    }

    if (hasRightAxis) {
      for (const tick of rightTicks) {
        const y = rightYScale(tick);
        const unit = config.rightYUnit || '';
        const compactUnit = config.rightYUnitCompact || unit === '%';
        const label = this._formatValue(tick, unit, compactUnit, config.pricePrecision);
        svg += `<line x1="${W - pad.right}" y1="${y}" x2="${W - pad.right + 4}" y2="${y}" stroke="var(--secondary-text-color, #888)" stroke-width="0.6" opacity="0.7"/>`;
        svg += `<text x="${W - pad.right + 6}" y="${y + 4}" text-anchor="start" font-size="${compact ? 10 : 11}" fill="var(--secondary-text-color, #888)">${this._escSvg(label)}</text>`;
      }
    }

    if (hasPriceAxis) {
      const axisX = W - pad.right + rightAxisSpace;
      for (let tick = priceYMin; tick <= priceYMax + priceStep * 0.01; tick += priceStep) {
        const y = priceYScale(tick);
        const label = this._formatValue(tick, config.priceTickUnit || config.priceYUnit, true, true);
        svg += `<text x="${axisX + 6}" y="${y + 4}" text-anchor="start" font-size="${compact ? 10 : 11}" fill="var(--secondary-text-color, #888)">${this._escSvg(label)}</text>`;
      }
    }

    const spanHours = (xMax - xMin) / 3600000;
    let xTickInterval;
    if (spanHours <= 6) xTickInterval = compact ? 2 : 1;
    else if (spanHours <= 12) xTickInterval = compact ? 3 : 2;
    else if (spanHours <= 24) xTickInterval = compact ? 6 : 3;
    else if (spanHours <= 36) xTickInterval = compact ? 8 : 6;
    else xTickInterval = compact ? 12 : 8;

    const startDate = new Date(xMin);
    const firstHour = fixedWindow && config.historyRange === 'today' ? new Date(xMin)
      : new Date(startDate.getFullYear(), startDate.getMonth(), startDate.getDate(), Math.ceil(startDate.getHours() / xTickInterval) * xTickInterval);
    for (let t = firstHour.getTime(); t <= xMax; t += xTickInterval * 3600000) {
      const x = xScale(t);
      if (x < pad.left || x > W - pad.right) continue;
      const d = new Date(t);
      let label;
      if (fixedWindow && config.historyRange === 'today') {
        label = d.toLocaleTimeString([], { timeZone: hass.config?.time_zone, hour: '2-digit', minute: '2-digit', hour12: false });
      } else if (spanHours > 24) {
        const day = d.toLocaleDateString([], { weekday: 'short' });
        label = day + ' ' + String(d.getHours()).padStart(2, '0') + ':00';
      } else {
        label = String(d.getHours()).padStart(2, '0') + ':00';
      }
      svg += `<line x1="${x}" y1="${pad.top}" x2="${x}" y2="${pad.top + chartH}" stroke="var(--divider-color, #e0e0e0)" stroke-width="0.3" opacity="0.55"/>`;
      svg += `<text x="${x}" y="${H - pad.bottom + 19}" text-anchor="middle" font-size="${compact ? 9 : 10}" fill="var(--secondary-text-color, #888)">${this._escSvg(label)}</text>`;
    }

    svg += `<rect x="${pad.left}" y="${pad.top}" width="${chartW}" height="${chartH}" fill="var(--card-background-color, transparent)" opacity="0.02" stroke="var(--divider-color, #e0e0e0)" stroke-width="0.5" rx="8"/>`;

    for (const band of activeBands) {
      for (const segment of band.segments) {
        const pathD = this._bandSegmentPath(
          segment,
          xScale,
          yScale,
          yMultiplier,
          band.intervalMs,
        );
        if (!pathD) continue;
        svg += `<path data-band="${this._escAttr(band.key)}" d="${pathD}" fill="${band.color}" opacity="${band.opacity}"/>`;
        svg += `<path d="${pathD}" fill="url(#ps-curtailment-hatch)" opacity="0.8"/>`;
      }
    }

    for (const series of chartSeries) {
      if (series.data.length === 0) continue;
      const step = config.stepLine !== undefined ? config.stepLine : mode === 'history';
      const seriesYScale = series.axis === 'price' ? priceYScale : series.axis === 'right' ? rightYScale : yScale;
      const seriesYMultiplier = series.axis === 'price' ? priceYMultiplier : series.axis === 'right' ? rightYMultiplier : yMultiplier;
      const seriesYMin = series.axis === 'price' ? priceYMin : series.axis === 'right' ? rightYMin : yMin;
      let pathD = '';

      for (let i = 0; i < series.data.length; i++) {
        const [t, v] = series.data[i];
        const x = xScale(t);
        const y = seriesYScale(v * seriesYMultiplier);
        if (i === 0) {
          pathD += `M${x},${y}`;
        } else if (step) {
          const prevX = xScale(series.data[i - 1][0]);
          const prevY = seriesYScale(series.data[i - 1][1] * seriesYMultiplier);
          pathD += `H${x}V${y}`;
        } else {
          pathD += `L${x},${y}`;
        }
      }

      if (series.fill) {
        const baseline = seriesYScale(Math.max(0, seriesYMin));
        const first = series.data[0];
        const last = series.data[series.data.length - 1];
        const fillD = pathD + `L${xScale(last[0])},${baseline}L${xScale(first[0])},${baseline}Z`;
        svg += `<path d="${fillD}" fill="${series.color}" opacity="${series.fillOpacity ?? 0.16}"/>`;
      }

      svg += `<path d="${pathD}" fill="none" stroke="${series.color}" stroke-width="${series.strokeWidth || 2.25}"${series.strokeDasharray ? ` stroke-dasharray="${this._escAttr(series.strokeDasharray)}"` : ''} stroke-linejoin="round" stroke-linecap="round"/>`;

      const marker = mode === 'tou' || mode === 'forecast'
        ? this._pointAt(series.data, Date.now())
        : series.data[series.data.length - 1];
      if (marker) {
        svg += `<circle cx="${xScale(marker[0])}" cy="${seriesYScale(marker[1] * seriesYMultiplier)}" r="${compact ? 3 : 4}" fill="${series.color}" stroke="var(--ha-card-background, var(--card-background-color, white))" stroke-width="2"/>`;
      }
    }

    if (mode === 'forecast' || mode === 'history' || mode === 'tou') {
      const nowX = xScale(Date.now());
      if (nowX >= pad.left && nowX <= W - pad.right) {
        svg += `<line x1="${nowX}" y1="${pad.top}" x2="${nowX}" y2="${pad.top + chartH}" stroke="var(--primary-color, #03a9f4)" stroke-width="1" stroke-dasharray="4,2" opacity="0.6"/>`;
        if (config.recordedHistory) {
          svg += `<text x="${nowX}" y="${pad.top - 4}" text-anchor="middle" font-size="10" fill="var(--primary-color, #03a9f4)">Now</text>`;
        }
      }
    }

    const title = config.title || '';
    const bandLegend = activeBands.map((band) => `
      <span class="legend-item band-legend">
        <span class="swatch band-swatch" style="background:${band.color}"></span>
        <span>${this._escHtml(band.name)}</span>
      </span>
    `).join('');
    const legend = allSeries.map((s) => this._legendItem(s, yMultiplier, rightYMultiplier, config)).join('') + bandLegend;
    const empty = chartSeries.length === 0 || chartSeries.every(s => s.data.length === 0);
    const accent = (chartSeries.find(s => s.color) || allSeries.find(s => s.color))?.color || 'var(--primary-color, #03a9f4)';

    this.shadowRoot.innerHTML = `
      <style>
        :host {
          display: block;
          min-width: 0;
          --ps-chart-accent: ${accent};
        }
        .card {
          background: var(--ha-card-background, var(--card-background-color, white));
          border-radius: var(--ha-card-border-radius, 12px);
          box-shadow: var(--ha-card-box-shadow, none);
          border: var(--ha-card-border-width, 1px) solid var(--ha-card-border-color, var(--divider-color, rgba(0,0,0,0.12)));
          border-top: 4px solid var(--ps-chart-accent);
          padding: 14px 14px 12px;
          overflow: hidden;
          box-sizing: border-box;
          position: relative;
        }
        .card::before {
          content: '';
          position: absolute;
          inset: 0;
          background: linear-gradient(135deg, var(--ps-chart-accent) 0%, transparent 34%);
          opacity: 0.055;
          pointer-events: none;
        }
        .head {
          display: flex;
          align-items: flex-start;
          justify-content: space-between;
          gap: 12px;
          margin-bottom: 8px;
          position: relative;
          z-index: 1;
        }
        .title {
          min-width: 0;
          color: var(--primary-text-color, #333);
          font-size: 15px;
          font-weight: 700;
          line-height: 1.25;
        }
        .legend {
          display: flex;
          flex-wrap: wrap;
          justify-content: flex-end;
          gap: 6px 10px;
          min-width: 120px;
          max-width: 58%;
        }
        .description {
          color: var(--secondary-text-color, #888);
          font-size: 12px;
          line-height: 1.4;
          margin-bottom: 8px;
          position: relative;
        }
        .legend-item {
          display: inline-flex;
          align-items: center;
          gap: 5px;
          min-width: 0;
          color: var(--secondary-text-color, #888);
          font: inherit;
          font-size: 11.5px;
          line-height: 1.2;
          white-space: nowrap;
          padding: 3px 6px;
          border-radius: 999px;
          border: 0;
          background: color-mix(in srgb, var(--secondary-background-color, transparent) 65%, transparent);
          cursor: pointer;
          transition: opacity 120ms ease, background 120ms ease;
        }
        .legend-item:hover {
          background: color-mix(in srgb, var(--secondary-background-color, transparent) 82%, var(--ps-chart-accent));
        }
        .legend-item.is-hidden {
          opacity: 0.42;
        }
        .swatch {
          width: 14px;
          height: 3px;
          border-radius: 999px;
          flex: 0 0 auto;
        }
        .band-swatch {
          height: 8px;
          border-radius: 2px;
          background-image: repeating-linear-gradient(135deg, transparent 0 3px, rgba(255,255,255,0.55) 3px 4px);
        }
        .value {
          color: var(--primary-text-color, #333);
          font-weight: 600;
        }
        svg {
          width: 100%;
          height: ${H}px;
          display: block;
          position: relative;
          z-index: 1;
        }
        .chart-wrap {
          position: relative;
          z-index: 1;
          isolation: isolate;
          touch-action: none;
        }
        .tooltip-line {
          position: absolute;
          top: 0;
          bottom: 0;
          width: 1px;
          background: var(--primary-color, #03a9f4);
          opacity: 0;
          pointer-events: none;
          transform: translateX(-0.5px);
          z-index: 2;
        }
        .tooltip {
          position: absolute;
          min-width: 140px;
          max-width: min(240px, calc(100% - 16px));
          padding: 8px 10px;
          border-radius: 8px;
          background: rgba(var(--rgb-card-background-color, 255, 255, 255), 0.22);
          color: var(--primary-text-color, #333);
          box-shadow: 0 8px 22px rgba(0, 0, 0, 0.28);
          border: 1px solid var(--divider-color, rgba(255,255,255,0.18));
          font-size: 12px;
          line-height: 1.35;
          opacity: 0;
          pointer-events: none;
          transform: translate(-50%, -100%);
          z-index: 4;
        }
        .tooltip-time {
          font-weight: 700;
          margin-bottom: 5px;
        }
        .tooltip-row {
          display: flex;
          align-items: center;
          justify-content: space-between;
          gap: 12px;
          white-space: nowrap;
        }
        .tooltip-name {
          display: inline-flex;
          align-items: center;
          min-width: 0;
          gap: 6px;
          color: var(--secondary-text-color, #888);
        }
        .tooltip-dot {
          width: 7px;
          height: 7px;
          border-radius: 999px;
          flex: 0 0 auto;
        }
        .tooltip-value {
          font-weight: 700;
        }
        .no-data {
          text-align: center;
          color: var(--secondary-text-color, #888);
          padding: 36px 0 40px;
          font-size: 14px;
          position: relative;
          z-index: 1;
        }
        @media (max-width: 520px) {
          .head {
            display: block;
          }
          .legend {
            max-width: none;
            justify-content: flex-start;
            margin-top: 8px;
          }
        }
      </style>
      <div class="card">
        <div class="head">
          <div class="title">${this._escHtml(title)}</div>
          <div class="legend">${legend}</div>
        </div>
        ${config.description ? `<div class="description">${this._escHtml(config.description)}</div>` : ''}
        ${empty
          ? `<div class="no-data">${this._escHtml(title)}<br>No data available</div>`
          : `<div class="chart-wrap">
              <svg viewBox="0 0 ${W} ${H}" xmlns="http://www.w3.org/2000/svg">${svg}</svg>
              <div class="tooltip-line"></div>
              <div class="tooltip"></div>
            </div>`
        }
      </div>
    `;

    this._attachLegendToggles(allSeries);
    if (!empty) {
      this._attachTooltip({
        allSeries: chartSeries,
        chartW,
        config,
        pad,
        spanHours,
        W,
        xMax,
        xMin,
        yMultiplier,
        rightYMultiplier,
      });
    }
  }

  _attachTooltip({ allSeries, chartW, config, pad, spanHours, W, xMax, xMin, yMultiplier, rightYMultiplier }) {
    const wrap = this.shadowRoot.querySelector('.chart-wrap');
    const svg = this.shadowRoot.querySelector('svg');
    const line = this.shadowRoot.querySelector('.tooltip-line');
    const tooltip = this.shadowRoot.querySelector('.tooltip');
    if (!wrap || !svg || !line || !tooltip) return;

    const hide = () => {
      line.style.opacity = '0';
      tooltip.style.opacity = '0';
    };

    const nearestPoint = (data, targetT) => {
      let best = null;
      let bestDistance = Infinity;
      for (const point of data) {
        const distance = Math.abs(point[0] - targetT);
        if (distance < bestDistance) {
          best = point;
          bestDistance = distance;
        }
      }
      return best;
    };

    const move = (event) => {
      const rect = svg.getBoundingClientRect();
      if (!rect.width) return;
      const localX = ((event.clientX - rect.left) / rect.width) * W;
      if (localX < pad.left || localX > W - pad.right) {
        hide();
        return;
      }

      const targetT = xMin + ((localX - pad.left) / chartW) * (xMax - xMin);
      const points = allSeries
        .map((series) => ({ series, point: config.recordedHistory || series.axis === 'price'
          ? (targetT >= series.data[0]?.[0] && targetT <= series.data[series.data.length - 1]?.[0] ? this._pointAt(series.data, targetT) : null)
          : nearestPoint(series.data, targetT) }))
        .filter((item) => item.point && Number.isFinite(item.point[1]));
      if (points.length === 0) {
        hide();
        return;
      }

      const anchorT = points.reduce((best, item) => (
        Math.abs(item.point[0] - targetT) < Math.abs(best - targetT) ? item.point[0] : best
      ), points[0].point[0]);
      const anchorX = pad.left + ((anchorT - xMin) / (xMax - xMin)) * chartW;
      const cssX = (anchorX / W) * rect.width;
      const rows = points.map(({ series, point }) => `
        <div class="tooltip-row">
          <span class="tooltip-name">
            <span class="tooltip-dot" style="background:${series.color}"></span>
            <span>${this._escHtml(series.name || '')}</span>
          </span>
          <span class="tooltip-value">${this._escHtml(this._seriesDisplayValue(series, point[1], yMultiplier, rightYMultiplier, config))}</span>
        </div>
      `).join('');

      tooltip.innerHTML = `
        <div class="tooltip-time">${this._escHtml(this._formatTooltipTime(anchorT, spanHours))}</div>
        ${rows}
      `;

      line.style.left = `${cssX}px`;
      line.style.opacity = '0.75';
      tooltip.style.left = `${_clampTooltipLeft(cssX, rect.width, tooltip.offsetWidth)}px`;
      tooltip.style.top = `${Math.max(34, rect.height - pad.bottom - 8)}px`;
      tooltip.style.opacity = '1';
    };

    svg.addEventListener('pointermove', move);
    svg.addEventListener('pointerleave', hide);
    svg.addEventListener('pointercancel', hide);
  }

  _attachLegendToggles(allSeries) {
    const buttons = this.shadowRoot.querySelectorAll('.legend-item[data-series-key]');
    buttons.forEach((button) => {
      button.addEventListener('click', () => {
        const key = button.dataset.seriesKey;
        if (!key) return;
        if (this._hiddenSeries.has(key)) {
          this._hiddenSeries.delete(key);
        } else {
          this._hiddenSeries.add(key);
        }
        this._scheduleRender();
      });
    });
  }

  _formatTooltipTime(timestamp, spanHours) {
    const d = new Date(timestamp);
    const options = spanHours > 24
      ? { weekday: 'short', hour: '2-digit', minute: '2-digit' }
      : { hour: '2-digit', minute: '2-digit' };
    if (this._config?.historyRange === 'today') options.timeZone = this._hass?.config?.time_zone;
    return d.toLocaleString([], options);
  }

  _legendItem(series, yMultiplier, rightYMultiplier, config) {
    const rawValue = config.mode === 'tou' || config.mode === 'forecast'
      ? this._currentValue(series.data)
      : this._lastValue(series.data);
    const value = rawValue === null
      ? ''
      : this._seriesDisplayValue(series, rawValue, yMultiplier, rightYMultiplier, config);
    const pressed = series.hidden ? 'false' : 'true';
    return `
      <button class="legend-item${series.hidden ? ' is-hidden' : ''}" type="button" data-series-key="${this._escAttr(series._key)}" aria-pressed="${pressed}">
        <span class="swatch" style="background:${series.color}"></span>
        <span>${this._escHtml(series.name || '')}</span>
        ${value ? `<span class="value">${this._escHtml(value)}</span>` : ''}
      </button>
    `;
  }

  _seriesDisplayValue(series, rawValue, yMultiplier, rightYMultiplier, config) {
    if (series.axis === 'price') {
      return this._formatValue(rawValue * (Number(config.priceYMultiplier) || 1), config.priceYUnit, true, true);
    }
    const rightAxis = series.axis === 'right';
    const multiplier = rightAxis ? rightYMultiplier : yMultiplier;
    const unit = rightAxis ? config.rightYUnit : config.yUnit;
    const compactUnit = rightAxis ? config.rightYUnitCompact : config.yUnitCompact;
    return this._formatValue(rawValue * multiplier, unit, compactUnit, config.pricePrecision);
  }

  _seriesKey(series, index) {
    return String(series.key || series.entity || series.name || `series_${index}`);
  }

  _lastValue(data) {
    for (let i = data.length - 1; i >= 0; i--) {
      const value = Number(data[i][1]);
      if (Number.isFinite(value)) return value;
    }
    return null;
  }

  _pointAt(data, timestamp) {
    if (!Array.isArray(data) || data.length === 0 || !Number.isFinite(timestamp)) return null;
    let current = null;
    for (const point of data) {
      if (!Array.isArray(point) || point.length < 2) continue;
      const t = Number(point[0]);
      const v = Number(point[1]);
      if (!Number.isFinite(t) || !Number.isFinite(v)) continue;
      if (t > timestamp) break;
      current = [t, v];
    }
    if (current) return [timestamp, current[1]];
    const first = data.find(point => Number.isFinite(Number(point?.[0])) && Number.isFinite(Number(point?.[1])));
    return first ? [Number(first[0]), Number(first[1])] : null;
  }

  _currentValue(data) {
    const point = this._pointAt(data, Date.now());
    return point ? Number(point[1]) : null;
  }

  _formatValue(value, unit, compactUnit, pricePrecision = false) {
    if (!Number.isFinite(value)) return '';
    const decimals = pricePrecision ? 2 : (Math.abs(value) >= 100 ? 0 : Math.abs(value) >= 10 ? 1 : 2);
    const suffix = unit ? `${compactUnit ? '' : ' '}${unit}` : '';
    return `${value.toFixed(decimals)}${suffix}`;
  }

  _niceStep(rawStep) {
    const safeStep = rawStep > 0 ? rawStep : 1;
    const mag = Math.pow(10, Math.floor(Math.log10(safeStep)));
    const residual = safeStep / mag;
    if (residual <= 1.5) return 1 * mag;
    if (residual <= 3) return 2 * mag;
    if (residual <= 7) return 5 * mag;
    return 10 * mag;
  }

  _getTouData(config, hass) {
    const entityId = config.entity;
    const stateObj = entityId ? hass.states[entityId] : null;
    if (!stateObj) return (config.series || []).map(s => ({ entity: s.entity, key: s.key, name: s.name, color: s.color, fill: false, axis: s.axis, data: [] }));

    const now = new Date();
    const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    const currentDow = now.getDay();
    const endOfDay = today.getTime() + 24 * 3600000 - 1;

    return (config.series || []).map(s => {
      const key = s.key;
      let data = [];

      // Format 1: schedule array with {time, buy, sell}
      const schedule = stateObj.attributes?.schedule;
      if (Array.isArray(schedule) && schedule.length > 0) {
        data = schedule.map(entry => {
          const [hours, mins] = String(entry.time).split(':').map(Number);
          const ts = today.getTime() + hours * 3600000 + (mins || 0) * 60000;
          return [ts, entry[key] || 0];
        });
        if (data.length > 0) {
          data.push([endOfDay, data[data.length - 1][1]]);
        }
        return { entity: s.entity, key: s.key, name: s.name, color: s.color, fill: false, axis: s.axis, data };
      }

      // Format 2: tou_schedule array with periods and windows
      const touSchedule = stateObj.attributes?.tou_schedule;
      if (Array.isArray(touSchedule) && touSchedule.length > 0) {
        const hourlyPrices = new Array(24).fill(null);
        touSchedule.forEach(period => {
          const windows = period.windows || [];
          windows.forEach(w => {
            if (currentDow >= w.from_day && currentDow <= w.to_day) {
              const fromHour = w.from_hour || 0;
              const toHour = w.to_hour || 24;
              if (fromHour <= toHour) {
                for (let h = fromHour; h < toHour && h < 24; h++) {
                  hourlyPrices[h] = period[key];
                }
              } else {
                for (let h = fromHour; h < 24; h++) hourlyPrices[h] = period[key];
                for (let h = 0; h < toHour; h++) hourlyPrices[h] = period[key];
              }
            }
          });
        });
        const defaultPrice = stateObj.attributes?.[key + '_price'] || touSchedule[0]?.[key] || 0;
        for (let h = 0; h < 24; h++) {
          if (hourlyPrices[h] === null) hourlyPrices[h] = defaultPrice;
          data.push([today.getTime() + h * 3600000, hourlyPrices[h]]);
        }
        data.push([endOfDay, hourlyPrices[23]]);
        return { entity: s.entity, key: s.key, name: s.name, color: s.color, fill: false, axis: s.axis, data };
      }

      // Format 3: flat price attribute
      const price = stateObj.attributes?.[key + '_price'];
      if (price !== undefined) {
        data = [
          [today.getTime(), price],
          [endOfDay, price],
        ];
      }

      return { entity: s.entity, key: s.key, name: s.name, color: s.color, fill: false, axis: s.axis, data };
    });
  }

  _getForecastData(config, hass) {
    const interval = (config.intervalMinutes || 5) * 60 * 1000;
    const now = Date.now();
    const start = Math.floor(now / interval) * interval;

    return (config.series || []).map(s => {
      const stateObj = s.entity ? hass.states[s.entity] : null;
      const attr = s.attribute || 'forecast_values_kw';
      const primaryValues = stateObj?.attributes?.[attr];
      const fallbackValues = s.fallbackAttribute
        ? stateObj?.attributes?.[s.fallbackAttribute]
        : undefined;
      const values = Array.isArray(primaryValues) ? primaryValues : fallbackValues;
      let data = [];
      if (Array.isArray(values)) {
        data = values.map((v, i) => [start + i * interval, v]);
      }
      return {
        entity: s.entity,
        key: s.key,
        name: s.name,
        color: s.color,
        fill: !!s.fill,
        strokeWidth: s.strokeWidth,
        strokeDasharray: s.strokeDasharray,
        axis: s.axis,
        data,
      };
    });
  }

  _getForecastBands(config, hass) {
    const intervalMs = Math.max(60000, Number(config.intervalMinutes || 5) * 60000);
    const start = Math.floor(Date.now() / intervalMs) * intervalMs;
    return (config.bands || []).flatMap((band, index) => {
      const stateObj = band.entity ? hass.states[band.entity] : null;
      const primaryLower = stateObj?.attributes?.[band.lowerAttribute];
      const fallbackLower = band.lowerFallbackAttribute
        ? stateObj?.attributes?.[band.lowerFallbackAttribute]
        : undefined;
      const lower = Array.isArray(primaryLower) ? primaryLower : fallbackLower;
      const delta = stateObj?.attributes?.[band.deltaAttribute];
      if (!Array.isArray(lower) || !Array.isArray(delta) || lower.length !== delta.length) {
        return [];
      }
      if (!lower.every(Number.isFinite) || !delta.every(Number.isFinite)) return [];

      const segments = [];
      let current = [];
      delta.forEach((value, slot) => {
        if (value > 1e-6) {
          current.push({
            t: start + slot * intervalMs,
            lower: Number(lower[slot]),
            upper: Number(lower[slot]) + Number(value),
            delta: Number(value),
          });
        } else if (current.length) {
          segments.push(current);
          current = [];
        }
      });
      if (current.length) segments.push(current);
      if (!segments.length) return [];
      return [{
        key: String(band.key || `band_${index}`),
        name: band.name || 'System Curtailment',
        color: band.color || '#607D8B',
        opacity: Number.isFinite(Number(band.opacity)) ? Number(band.opacity) : 0.22,
        intervalMs,
        segments,
      }];
    });
  }

  _bandSegmentPath(segment, xScale, yScale, yMultiplier, intervalMs) {
    if (!Array.isArray(segment) || !segment.length) return '';
    const first = segment[0];
    const last = segment[segment.length - 1];
    const endT = last.t + intervalMs;
    const upper = segment.map((point, index) => (
      `${index === 0 ? 'M' : 'L'}${xScale(point.t)},${yScale(point.upper * yMultiplier)}`
    )).join('');
    const lower = [...segment].reverse().map((point) => (
      `L${xScale(point.t)},${yScale(point.lower * yMultiplier)}`
    )).join('');
    return `${upper}L${xScale(endT)},${yScale(last.upper * yMultiplier)}`
      + `L${xScale(endT)},${yScale(last.lower * yMultiplier)}${lower}`
      + `L${xScale(first.t)},${yScale(first.upper * yMultiplier)}Z`;
  }

  _getHistoryData(config, hass) {
    const window = this._historyWindow(config);
    const now = window.nowMs;
    const start = window.startMs;
    const end = window.endMs;
    return (config.series || []).map(s => {
      const stateObj = s.entity ? hass.states[s.entity] : null;
      const cached = this._historyCache.get(s.entity) || [];
      const rawData = cached.length
        ? cached
        : this._statePoint(stateObj, now);
      const data = config.recordedHistory || s.axis === 'price'
        ? this._priceHistoryPoints(cached, stateObj, window)
        : this._projectHistoryToNow(rawData, stateObj, now, start, end);
      const filtered = this._filterSeriesData(data, s);
      return { entity: s.entity, key: s.key, name: s.name, color: s.color, fill: !!s.fill, strokeWidth: s.strokeWidth, axis: s.axis, data: filtered.filter(([t]) => t >= start && t <= end) };
    });
  }

  _priceHistoryPoints(cached, stateObj, window) {
    // Preserve signed observations; never fill earlier gaps or future hours.
    const { startMs, nowMs } = window;
    const points = cached.filter(([t, v]) => Number.isFinite(t) && Number.isFinite(v) && t >= startMs && t <= nowMs)
      .map(point => [...point]).sort((a, b) => a[0] - b[0]);
    const state = stateObj?.state;
    const value = state == null || String(state).trim() === '' ? NaN : Number(state);
    if (!Number.isFinite(value)) return points;
    const observed = Date.parse(stateObj?.last_updated || stateObj?.last_changed || '');
    if (Number.isFinite(observed) && observed <= nowMs) {
      const t = Math.max(startMs, observed);
      if (!points.length || t > points[points.length - 1][0]) points.push([t, value]);
    }
    if (points.length && points[points.length - 1][0] < nowMs) points.push([nowMs, value]);
    return points;
  }

  _filterSeriesData(data, seriesConfig) {
    const minValue = Number(seriesConfig?.minValue);
    const maxValue = Number(seriesConfig?.maxValue);
    const hasMin = Number.isFinite(minValue);
    const hasMax = Number.isFinite(maxValue);
    if (!hasMin && !hasMax) return data;
    return (Array.isArray(data) ? data : []).filter(([, value]) => (
      (!hasMin || value >= minValue) && (!hasMax || value <= maxValue)
    ));
  }

  _projectHistoryToNow(data, stateObj, now, start, end) {
    const points = (Array.isArray(data) ? data : [])
      .map(([t, v]) => [Number(t), Number(v)])
      .filter(([t, v]) => Number.isFinite(t) && Number.isFinite(v))
      .sort((a, b) => a[0] - b[0]);
    const value = Number(stateObj?.state);
    if (!Number.isFinite(value) || now < start || now > end) return points;

    if (points.length === 0) {
      return [[Math.max(start, now - 3600000), value], [now, value]];
    }

    const projected = points.filter(([t]) => t <= now);
    if (projected.length === 0) {
      return [[start, value], [now, value]];
    }

    const last = projected[projected.length - 1];
    if (last[0] < now) {
      projected.push([now, value]);
    } else {
      projected[projected.length - 1] = [last[0], value];
    }
    return projected;
  }

  _statePoint(stateObj, now) {
    const value = Number(stateObj?.state);
    if (!Number.isFinite(value)) return [];
    const changed = Date.parse(stateObj?.last_updated || stateObj?.last_changed || '');
    const t = Number.isFinite(changed) ? changed : now;
    return [[Math.max(t, now - 3600000), value], [now, value]];
  }

  async _loadHistoryData(config, hass) {
    if (!hass || typeof hass.callApi !== 'function') return;
    const entities = (config.series || []).map(s => s.entity).filter(Boolean);
    if (!entities.length) return;
    const window = this._historyWindow(config);
    const start = new Date(window.startMs);
    const end = new Date(window.queryEndMs);
    const key = `${entities.join(',')}|${window.startMs}|${window.endMs}|${Math.floor(window.queryEndMs / 300000)}`;
    if (this._historyRequestKey === key) return;
    this._historyRequestKey = key;

    try {
      const query = new URLSearchParams({
        filter_entity_id: entities.join(','),
        end_time: end.toISOString(),
        no_attributes: '1',
        significant_changes_only: '0',
      });
      const response = await hass.callApi('GET', `history/period/${start.toISOString()}?${query.toString()}`);
      const next = new Map();
      if (Array.isArray(response)) {
        for (const series of response) {
          if (!Array.isArray(series) || series.length === 0) continue;
          const entityId = series[0]?.entity_id;
          if (!entityId) continue;
          const points = series
            .map((p) => [Date.parse(p.last_updated || p.last_changed), Number(p.state)])
            .filter(([t, v]) => Number.isFinite(t) && Number.isFinite(v));
          next.set(entityId, points);
        }
      }
      for (const entityId of entities) {
        this._historyCache.set(entityId, next.get(entityId) || []);
      }
      this._scheduleRender();
    } catch (err) {
      // History is an enhancement; the chart still renders current state fallback.
    }
  }

  _historyWindow(config) {
    const now = new Date();
    const nowMs = now.getTime();
    if (config.historyRange === 'today') {
      const timeZone = this._hass?.config?.time_zone;
      const parts = this._localCalendarParts(nowMs, timeZone);
      const day = Date.UTC(parts.year, parts.month - 1, parts.day);
      const start = new Date(this._localMidnight(day, timeZone));
      const end = new Date(this._localMidnight(day + 86400000, timeZone));
      return {
        startMs: start.getTime(),
        endMs: end.getTime(),
        queryEndMs: Math.min(nowMs, end.getTime()),
        nowMs,
      };
    }
    const spanHours = config.historyHours || 24;
    const startMs = nowMs - spanHours * 3600000;
    return {
      startMs,
      endMs: nowMs,
      queryEndMs: nowMs,
      nowMs,
    };
  }

  _localCalendarParts(timestamp, timeZone) {
    const parts = new Intl.DateTimeFormat('en-GB', {
      timeZone, year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
    }).formatToParts(new Date(timestamp));
    return Object.fromEntries(parts.filter(part => part.type !== 'literal').map(part => [part.type, Number(part.value)]));
  }

  _localMidnight(day, timeZone) {
    let timestamp = day;
    for (let i = 0; i < 3; i++) {
      const p = this._localCalendarParts(timestamp, timeZone);
      timestamp += day - Date.UTC(p.year, p.month - 1, p.day, p.hour, p.minute, p.second);
    }
    return timestamp;
  }

  _escSvg(str) {
    return String(str).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  _escHtml(str) {
    return this._escSvg(str);
  }

  _escAttr(str) {
    return this._escSvg(str);
  }
}

if (!customElements.get('power-sync-chart')) {
  customElements.define('power-sync-chart', PowerSyncChart);
}

// ─── PowerSyncForecastSummary Custom Element ─────────────────────
// Compact metric summary for LP forecast entities. Built-in HA entity cards
// truncate long forecast names and price units too aggressively in a stack.

class PowerSyncForecastSummary extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: 'open' });
    this._config = null;
    this._hass = null;
  }

  setConfig(config) {
    this._config = config;
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
  }

  getCardSize() {
    return 1;
  }

  _render() {
    if (!this._config || !this._hass) return;

    const items = Array.isArray(this._config.items) ? this._config.items : [];
    // LEAK FIX: only touch the DOM when the rendered output actually changed.
    // set hass fires on EVERY state change (constant with the 2s local poll);
    // the old code rebuilt this whole subtree every time, orphaning ha-icon /
    // DOM nodes that accumulated (~15k detached nodes/min in testing).
    const html = `
      <style>
        ha-card {
          padding: 14px;
          overflow: hidden;
        }
        .grid {
          display: grid;
          grid-template-columns: repeat(auto-fit, minmax(158px, 1fr));
          gap: 12px;
        }
        .metric {
          min-width: 0;
          padding: 12px 14px;
          border-radius: 10px;
          background: rgba(127, 127, 127, 0.08);
          border: 1px solid var(--divider-color);
        }
        .header {
          display: grid;
          grid-template-columns: 22px minmax(0, 1fr);
          gap: 8px;
          align-items: center;
          min-width: 0;
          color: var(--secondary-text-color);
        }
        ha-icon {
          width: 20px;
          height: 20px;
          color: var(--primary-color);
        }
        .name {
          min-width: 0;
          overflow: hidden;
          text-overflow: ellipsis;
          white-space: nowrap;
          font-size: 13px;
          font-weight: 700;
          line-height: 1.2;
          letter-spacing: 0;
        }
        .reading {
          display: flex;
          flex-wrap: wrap;
          align-items: baseline;
          gap: 7px;
          min-width: 0;
          margin-top: 10px;
          color: var(--primary-text-color);
        }
        .forecast-window {
          margin-top: 6px;
          color: var(--secondary-text-color);
          font-size: 12px;
          line-height: 1.4;
        }
        .value {
          flex: 0 1 auto;
          min-width: 0;
          overflow: hidden;
          text-overflow: ellipsis;
          font-size: 30px;
          font-weight: 500;
          line-height: 1;
          letter-spacing: 0;
        }
        .unit {
          flex: 0 0 auto;
          color: var(--secondary-text-color);
          font-size: 13px;
          font-weight: 700;
          line-height: 1.1;
          white-space: nowrap;
          letter-spacing: 0;
        }
        @media (max-width: 640px) {
          ha-card {
            padding: 12px;
          }
          .grid {
            grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
            gap: 10px;
          }
          .metric {
            padding: 11px 12px;
          }
          .value {
            font-size: 26px;
          }
          .unit {
            font-size: 12px;
          }
        }
      </style>
      <ha-card>
        <div class="grid">
          ${items.map((item) => this._renderMetric(item)).join('')}
        </div>
      </ha-card>
    `;
    if (html === this._lastRenderedHtml) return;
    this._lastRenderedHtml = html;
    this.shadowRoot.innerHTML = html;
  }

  _renderMetric(item) {
    const stateObj = this._hass.states[item.entity];
    const reading = this._formatReading(item, stateObj);
    const hours = stateObj?.attributes?.forecast_hours;
    const windowLabel = typeof hours === 'number' && Number.isFinite(hours) && hours > 0
      ? `Next ${Number(hours.toFixed(2))} ${hours === 1 ? 'hour' : 'hours'}`
      : 'Optimizer forecast window';
    return `
      <div class="metric">
        <div class="header">
          <ha-icon icon="${this._escAttr(item.icon || 'mdi:chart-line')}"></ha-icon>
          <div class="name">${this._escHtml(item.name || stateObj?.attributes?.friendly_name || item.entity)}</div>
        </div>
        <div class="forecast-window">${this._escHtml(windowLabel)}</div>
        <div class="reading">
          <span class="value">${this._escHtml(reading.value)}</span>
          <span class="unit">${this._escHtml(reading.unit)}</span>
        </div>
      </div>
    `;
  }

  _formatReading(item, stateObj) {
    if (!stateObj || ['unknown', 'unavailable'].includes(stateObj.state)) {
      return { value: '--', unit: item.unit || '' };
    }

    const raw = Number(stateObj.state);
    if (!Number.isFinite(raw)) {
      return { value: stateObj.state, unit: stateObj.attributes?.unit_of_measurement || item.unit || '' };
    }

    if (item.price) {
      const meta = _priceMeta(this._hass, item.entity);
      const value = raw * 100;
      return { value: value.toFixed(2), unit: meta.minorPriceUnit };
    }

    const decimals = Number.isInteger(item.decimals)
      ? item.decimals
      : (Math.abs(raw) >= 100 ? 0 : 1);
    return {
      value: raw.toFixed(decimals),
      unit: stateObj.attributes?.unit_of_measurement || item.unit || '',
    };
  }

  _escHtml(value) {
    return String(value ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  _escAttr(value) {
    return this._escHtml(value);
  }
}

if (!customElements.get('power-sync-forecast-summary')) {
  customElements.define('power-sync-forecast-summary', PowerSyncForecastSummary);
}

// ─── PowerSyncBatteryHealth Custom Element ──────────────────────
// A compact, data-dense health card for aggregate and per-pack capacity data.

class PowerSyncBatteryHealth extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: 'open' });
    this._config = null;
    this._hass = null;
  }

  setConfig(config) {
    this._config = config || {};
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
  }

  getCardSize() {
    return 4;
  }

  _render() {
    if (!this._config || !this._hass) return;

    const entity = this._config.entity;
    const stateObj = this._hass.states?.[entity];
    const attrs = stateObj?.attributes || {};
    const health = this._number(stateObj?.state);
    const original = this._number(attrs.original_capacity_kwh);
    const current = this._number(attrs.current_capacity_kwh);
    const soh = this._number(attrs.state_of_health_percent);
    const source = attrs.source;
    const sourceLabel = this._sourceLabel(source);
    const scanLabel = this._dateLabel(attrs.last_scan);
    const packs = this._packRows(attrs);
    const reportedPackCount = this._validatedPackCount(attrs.battery_count);
    const displayedPackCount = Number.isFinite(reportedPackCount) ? reportedPackCount : packs.length;
    const hasCapacity = Number.isFinite(current) && Number.isFinite(original);
    const calculatedHealth = hasCapacity && original > 0 ? (current / original) * 100 : NaN;
    const displayHealth = Number.isFinite(health) ? health : (Number.isFinite(soh) ? soh : calculatedHealth);
    const hasFollower = packs.some(pack => pack.role === 'follower' || pack.isFollower);
    const available = Number.isFinite(displayHealth) || hasCapacity || packs.length > 0;

    // LEAK FIX: build HTML and only write the DOM when it changed (same as
    // forecast-summary) — avoids rebuilding this subtree on every 2s hass update.
    const html = `
      <style>
        ha-card {
          overflow: hidden;
          padding: 0;
        }
        .shell {
          display: grid;
          gap: 16px;
          padding: 18px;
          min-width: 0;
        }
        .header {
          display: grid;
          grid-template-columns: minmax(0, 1fr) auto;
          gap: 12px;
          align-items: center;
          min-width: 0;
        }
        .title {
          min-width: 0;
          color: var(--primary-text-color);
          font-size: 20px;
          font-weight: 800;
          line-height: 1.15;
          letter-spacing: 0;
        }
        .subtitle {
          min-width: 0;
          margin-top: 3px;
          color: var(--secondary-text-color);
          font-size: 12px;
          font-weight: 700;
          line-height: 1.25;
          letter-spacing: 0;
          text-transform: uppercase;
        }
        .header ha-icon {
          width: 28px;
          height: 28px;
          color: var(--primary-color);
        }
        .summary {
          display: grid;
          grid-template-columns: minmax(118px, 0.72fr) minmax(0, 1fr);
          gap: 16px;
          align-items: stretch;
          min-width: 0;
        }
        .score {
          display: grid;
          align-content: center;
          min-width: 0;
          padding: 16px;
          border-radius: 8px;
          background: linear-gradient(135deg, color-mix(in srgb, var(--primary-color, #03a9f4) 20%, transparent), rgba(127, 127, 127, 0.08));
          border: 1px solid color-mix(in srgb, var(--primary-color, #03a9f4) 28%, var(--divider-color));
        }
        .score-value {
          min-width: 0;
          overflow-wrap: anywhere;
          color: var(--primary-text-color);
          font-size: 40px;
          font-weight: 850;
          line-height: 0.95;
          letter-spacing: 0;
        }
        .score-value small {
          font-size: 20px;
          font-weight: 800;
        }
        .score-label {
          margin-top: 8px;
          color: var(--secondary-text-color);
          font-size: 12px;
          font-weight: 700;
          line-height: 1.2;
          letter-spacing: 0;
        }
        .details {
          display: grid;
          align-content: center;
          gap: 12px;
          min-width: 0;
        }
        .capacity-line {
          display: flex;
          flex-wrap: wrap;
          align-items: baseline;
          gap: 6px;
          min-width: 0;
          color: var(--primary-text-color);
          font-size: 15px;
          font-weight: 800;
          line-height: 1.25;
          letter-spacing: 0;
        }
        .capacity-line span {
          color: var(--secondary-text-color);
          font-size: 13px;
          font-weight: 700;
        }
        .bar {
          position: relative;
          overflow: hidden;
          height: 12px;
          border-radius: 999px;
          background: rgba(127, 127, 127, 0.16);
        }
        .bar::after {
          content: "";
          position: absolute;
          inset: 0 auto 0 86.96%;
          width: 2px;
          background: color-mix(in srgb, var(--primary-text-color) 42%, transparent);
        }
        .fill {
          position: absolute;
          inset: 0 auto 0 0;
          width: var(--fill);
          max-width: 100%;
          border-radius: inherit;
          background: linear-gradient(90deg, #43a047, #f6bf26);
        }
        .meta {
          display: flex;
          flex-wrap: wrap;
          gap: 7px;
          min-width: 0;
        }
        .pill {
          min-width: 0;
          max-width: 100%;
          padding: 5px 8px;
          border-radius: 999px;
          background: rgba(127, 127, 127, 0.10);
          color: var(--secondary-text-color);
          font-size: 12px;
          font-weight: 700;
          line-height: 1.15;
          letter-spacing: 0;
        }
        .packs {
          display: grid;
          gap: 8px;
          min-width: 0;
        }
        .pack {
          display: grid;
          grid-template-columns: minmax(124px, 1fr) minmax(110px, 0.85fr) auto;
          gap: 10px;
          align-items: center;
          min-width: 0;
          padding: 10px 0;
          border-top: 1px solid var(--divider-color);
        }
        .pack-name {
          min-width: 0;
          color: var(--primary-text-color);
          font-size: 13px;
          font-weight: 800;
          line-height: 1.25;
          letter-spacing: 0;
          overflow-wrap: anywhere;
        }
        .pack-meta {
          margin-top: 2px;
          color: var(--secondary-text-color);
          font-size: 11px;
          font-weight: 700;
          line-height: 1.25;
          letter-spacing: 0;
        }
        .pack-bar {
          min-width: 0;
        }
        .pack-value {
          color: var(--primary-text-color);
          font-size: 18px;
          font-weight: 850;
          line-height: 1;
          letter-spacing: 0;
          white-space: nowrap;
        }
        .note {
          color: var(--secondary-text-color);
          font-size: 12px;
          font-style: italic;
          line-height: 1.35;
          letter-spacing: 0;
        }
        .empty {
          padding: 6px 0 2px;
          color: var(--secondary-text-color);
          font-size: 13px;
          font-weight: 700;
          line-height: 1.35;
          letter-spacing: 0;
        }
        @media (max-width: 640px) {
          .shell {
            padding: 14px;
            gap: 14px;
          }
          .summary {
            grid-template-columns: 1fr;
          }
          .score-value {
            font-size: 34px;
          }
          .pack {
            grid-template-columns: minmax(0, 1fr) auto;
          }
          .pack-bar {
            grid-column: 1 / -1;
            grid-row: 2;
          }
        }
      </style>
      <ha-card>
        <div class="shell">
          <div class="header">
            <div>
              <div class="title">Battery Health</div>
              <div class="subtitle">${this._escHtml(this._subtitle(source, displayedPackCount))}</div>
            </div>
            <ha-icon icon="mdi:battery-heart-variant"></ha-icon>
          </div>
          ${available ? `
            <div class="summary">
              <div class="score">
                <div class="score-value">${this._formatPercent(displayHealth, true)}</div>
                <div class="score-label">${source === 'inverter_modbus' ? 'State of health' : 'Measured vs rated capacity'}</div>
              </div>
              <div class="details">
                ${hasCapacity ? `
                  <div class="capacity-line">${this._formatKwh(current)} <span>available of ${this._formatKwh(original)} rated</span></div>
                  ${this._renderBar(displayHealth)}
                ` : this._renderBar(displayHealth)}
                <div class="meta">
                  ${sourceLabel ? `<div class="pill">Source: ${this._escHtml(sourceLabel)}</div>` : ''}
                  ${scanLabel ? `<div class="pill">Last scan: ${this._escHtml(scanLabel)}</div>` : ''}
                  ${displayedPackCount ? `<div class="pill">${displayedPackCount} ${displayedPackCount === 1 ? 'pack' : 'packs'}</div>` : ''}
                </div>
              </div>
            </div>
            ${packs.length ? `<div class="packs">${packs.map(pack => this._renderPack(pack)).join('')}</div>` : ''}
            ${hasCapacity && displayedPackCount > packs.length ? `<div class="note">${packs.length} of ${displayedPackCount} packs reported individually; capacity is the site total from the source and can leave out a pack that has dropped out.</div>` : ''}
            ${hasFollower ? '<div class="note">Follower capacity is inferred from aggregate gateway data.</div>' : ''}
          ` : '<div class="empty">No battery health data available yet.</div>'}
        </div>
      </ha-card>
    `;
    if (html === this._lastRenderedHtml) return;
    this._lastRenderedHtml = html;
    this.shadowRoot.innerHTML = html;
  }

  _packRows(attrs) {
    const reportedCount = this._validatedPackCount(attrs.battery_count);
    const count = Number.isFinite(reportedCount) ? reportedCount : 8;
    const rows = [];
    for (let index = 1; index <= count; index++) {
      const health = this._number(attrs[`battery_${index}_health_percent`]);
      if (!Number.isFinite(health)) continue;
      const role = String(attrs[`battery_${index}_role`] || '').toLowerCase();
      const isFollower = attrs[`battery_${index}_is_follower`] === true;
      const isExpansion = attrs[`battery_${index}_is_expansion`] === true;
      rows.push({
        index,
        health,
        label: attrs[`battery_${index}_label`] || this._fallbackPackLabel(index, role, isFollower, isExpansion),
        role,
        isFollower,
        capacityKwh: this._number(attrs[`battery_${index}_original_kwh`]),
      });
    }
    return rows;
  }

  _validatedPackCount(value) {
    const count = this._number(value);
    return Number.isInteger(count) && count > 0 && count <= 64 ? count : NaN;
  }

  _fallbackPackLabel(index, role, isFollower, isExpansion) {
    if (role === 'leader') return 'Leader Powerwall';
    if (role === 'follower' || isFollower) return 'Follower Powerwall';
    if (role === 'expansion' || isExpansion) return `Expansion Pack ${index}`;
    return `Powerwall ${index}`;
  }

  _renderPack(pack) {
    const capacity = Number.isFinite(pack.capacityKwh)
      ? `${this._formatKwh(pack.capacityKwh)} measured`
      : this._roleLabel(pack);
    return `
      <div class="pack">
        <div>
          <div class="pack-name">${this._escHtml(pack.label)}</div>
          <div class="pack-meta">${this._escHtml(capacity)}</div>
        </div>
        <div class="pack-bar">${this._renderBar(pack.health)}</div>
        <div class="pack-value">${this._formatPercent(pack.health, false)}</div>
      </div>
    `;
  }

  _renderBar(value) {
    if (!Number.isFinite(value)) return '';
    const fill = Math.max(0, Math.min(100, (value / 115) * 100));
    return `<div class="bar" aria-hidden="true"><div class="fill" style="--fill:${fill.toFixed(2)}%"></div></div>`;
  }

  _roleLabel(pack) {
    if (pack.role === 'leader') return 'Leader';
    if (pack.role === 'follower' || pack.isFollower) return 'Follower';
    if (pack.role === 'expansion') return 'Expansion';
    return `Pack ${pack.index}`;
  }

  _subtitle(source, packCount) {
    if (source === 'inverter_modbus') return 'Inverter reported state of health';
    if (packCount > 0) return 'Gateway capacity scan';
    return 'Capacity summary';
  }

  _sourceLabel(source) {
    const labels = {
      ha_local_tedapi: 'local gateway',
      ha_fleet_api_relay: 'Fleet API relay',
      mobile_app_tedapi: 'mobile local scan',
      mobile_app: 'mobile app',
      mobile_app_cloud_rsa: 'mobile cloud RSA',
      fleet_api: 'Fleet API',
      inverter_modbus: 'inverter Modbus',
    };
    return labels[source] || source || '';
  }

  _dateLabel(value) {
    if (!value) return '';
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value).slice(0, 10);
    return date.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
  }

  _formatKwh(value) {
    if (!Number.isFinite(value)) return '-- kWh';
    return `${value.toFixed(1)} kWh`;
  }

  _formatPercent(value, includeSmallUnit) {
    if (!Number.isFinite(value)) return '--';
    const unit = includeSmallUnit ? '<small>%</small>' : '%';
    return `${value.toFixed(1)}${unit}`;
  }

  _number(value) {
    const n = Number(value);
    return Number.isFinite(n) ? n : NaN;
  }

  _escHtml(value) {
    return String(value ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }
}

if (!customElements.get('power-sync-battery-health')) {
  customElements.define('power-sync-battery-health', PowerSyncBatteryHealth);
}

// ─── PowerSyncOptimizationPlan Custom Element ───────────────────
// API-backed Smart Optimization card that mirrors the mobile 24-hour view.

const OPTIMIZATION_PLAN_FETCH_INTERVAL_MS = 45000;
const OPTIMIZATION_PLAN_PENDING_RETRY_MS = 5000;
const OPTIMIZATION_PLAN_CACHE = window.__powerSyncOptimizationPlanCache || new Map();
window.__powerSyncOptimizationPlanCache = OPTIMIZATION_PLAN_CACHE;

class PowerSyncOptimizationPlan extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: 'open' });
    this._config = null;
    this._hass = null;
    this._data = null;
    this._error = null;
    this._loading = false;
    this._lastFetch = 0;
    this._renderQueued = false;
    this._resizeObserver = null;
    this._lastRenderSignature = '';
  }

  setConfig(config) {
    const previousPath = this._optimizationPath();
    this._config = config || {};
    const nextPath = this._optimizationPath();
    if (previousPath !== nextPath) {
      this._data = null;
      this._error = null;
      this._lastFetch = 0;
    }
    this._lastRenderSignature = '';
    this._restoreCachedData(nextPath);
    this._scheduleRender();
    this._maybeLoadData(true);
  }

  set hass(hass) {
    this._hass = hass;
    this._maybeLoadData(false);
    this._scheduleRenderIfChanged();
  }

  connectedCallback() {
    if (!this._resizeObserver && 'ResizeObserver' in window) {
      this._resizeObserver = new ResizeObserver(() => this._scheduleRenderIfChanged());
      this._resizeObserver.observe(this);
    }
    this._maybeLoadData(true);
    this._scheduleRender();
  }

  disconnectedCallback() {
    if (this._resizeObserver) {
      this._resizeObserver.disconnect();
      this._resizeObserver = null;
    }
  }

  getCardSize() {
    return 6;
  }

  _optimizationPath() {
    return this._config?.optimizationPath || 'power_sync/optimization';
  }

  _hasDetailedSchedule(data = this._data) {
    const schedule = data?.schedule || {};
    return Array.isArray(schedule.timestamps) && schedule.timestamps.length > 0;
  }

  _restoreCachedData(path = this._optimizationPath(), force = false) {
    if (force) return false;
    const cached = OPTIMIZATION_PLAN_CACHE.get(path);
    if (!cached?.data) return false;
    const fetchedAt = cached.fetchedAt || 0;
    const maxAge = this._hasDetailedSchedule(cached.data)
      ? OPTIMIZATION_PLAN_FETCH_INTERVAL_MS
      : OPTIMIZATION_PLAN_PENDING_RETRY_MS;
    if (Date.now() - fetchedAt >= maxAge) return false;
    this._data = cached.data;
    this._error = null;
    this._lastFetch = fetchedAt;
    return true;
  }

  _maybeLoadData(force) {
    if (!this._config || !this._hass || typeof this._hass.callApi !== 'function') return;
    const now = Date.now();
    if (this._loading) return;
    if (this._data && !force) {
      const maxAge = this._hasDetailedSchedule()
        ? OPTIMIZATION_PLAN_FETCH_INTERVAL_MS
        : OPTIMIZATION_PLAN_PENDING_RETRY_MS;
      if (now - this._lastFetch < maxAge) return;
    }

    const path = this._optimizationPath();
    if (this._restoreCachedData(path, force)) {
      this._scheduleRender();
      return;
    }

    const cached = OPTIMIZATION_PLAN_CACHE.get(path);
    if (cached?.promise) {
      this._adoptLoadPromise(path, cached.promise);
      return;
    }

    this._loadData(path);
  }

  _adoptLoadPromise(path, promise) {
    this._loading = true;
    promise
      .then((response) => {
        if (path !== this._optimizationPath()) return;
        const cached = OPTIMIZATION_PLAN_CACHE.get(path);
        this._data = response || null;
        this._error = null;
        this._lastFetch = cached?.fetchedAt || Date.now();
      })
      .catch((err) => {
        if (path !== this._optimizationPath()) return;
        this._error = err?.message || 'Optimization API unavailable';
      })
      .finally(() => {
        this._loading = false;
        this._scheduleRender();
      });
  }

  async _loadData(path = this._optimizationPath()) {
    this._loading = true;
    const request = this._hass.callApi('GET', path);
    const previous = OPTIMIZATION_PLAN_CACHE.get(path);
    OPTIMIZATION_PLAN_CACHE.set(path, { ...(previous || {}), promise: request });
    try {
      const response = await request;
      this._data = response || null;
      this._error = null;
      this._lastFetch = Date.now();
      OPTIMIZATION_PLAN_CACHE.set(path, {
        data: this._data,
        fetchedAt: this._lastFetch,
      });
    } catch (err) {
      this._error = err?.message || 'Optimization API unavailable';
      const cached = OPTIMIZATION_PLAN_CACHE.get(path);
      if (cached?.promise === request) {
        if (previous?.data) {
          OPTIMIZATION_PLAN_CACHE.set(path, previous);
        } else {
          OPTIMIZATION_PLAN_CACHE.delete(path);
        }
      }
    } finally {
      this._loading = false;
      this._scheduleRender();
    }
  }

  _scheduleRender() {
    if (this._renderQueued) return;
    this._renderQueued = true;
    requestAnimationFrame(() => {
      this._renderQueued = false;
      this._render();
    });
  }

  _scheduleRenderIfChanged() {
    const signature = this._renderSignature();
    if (signature !== this._lastRenderSignature) {
      this._scheduleRender();
    }
  }

  _entityStateSignature(entityId, attributeNames = []) {
    const state = this._hass?.states?.[entityId];
    if (!state) return `${entityId || ''}:missing`;
    const attrs = attributeNames.map(name => state.attributes?.[name]);
    return JSON.stringify([entityId, state.state, ...attrs]);
  }

  _renderSignature() {
    const width = this.getBoundingClientRect().width || 0;
    const compact = width < 560 ? 'compact' : 'wide';
    const priceMeta = _priceMeta(this._hass, this._config?.importPriceEntity);
    return JSON.stringify({
      path: this._optimizationPath(),
      fetched: this._lastFetch,
      loading: this._loading,
      error: this._error,
      compact,
      priceMeta,
      reserveForecastQuality: this._reserveDetails().forecastQuality,
      exportReserveDecision: this._currentExportReserveDecision(),
      forceCharge: this._entityStateSignature(this._config?.forceChargeEntity, ['windows']),
      forceDischarge: this._entityStateSignature(this._config?.forceDischargeEntity, ['windows']),
    });
  }

  _render() {
    if (!this._config) return;
    this._lastRenderSignature = this._renderSignature();

    const model = this._buildModel();
    const availability = this._optimizerAvailability();
    const hasSchedule = model.points.length > 0 && !availability?.blocking;
    const priceMeta = _priceMeta(this._hass, this._config.importPriceEntity);
    const box = this.getBoundingClientRect();
    const compact = (box.width || 640) < 560;
    const actions = availability?.blocking ? [] : hasSchedule ? this._actionRangesFromApi() : this._fallbackActionRanges();
    const batteryWindows = this._batteryWindowsFromActions(actions, model);

    this.shadowRoot.innerHTML = `
      <style>
        ha-card {
          padding: 16px;
          overflow: hidden;
        }
        .header {
          display: flex;
          justify-content: space-between;
          align-items: flex-start;
          gap: 12px;
          margin-bottom: 12px;
        }
        .title {
          margin: 0;
          color: var(--primary-text-color);
          font-size: 18px;
          font-weight: 800;
          line-height: 1.15;
          letter-spacing: 0;
        }
        .subtitle {
          margin-top: 4px;
          color: var(--secondary-text-color);
          font-size: 12px;
          font-weight: 600;
          line-height: 1.3;
        }
        .refresh {
          flex: 0 0 auto;
          width: 34px;
          height: 34px;
          border: 1px solid var(--divider-color);
          border-radius: 8px;
          background: var(--ha-card-background, var(--card-background-color, #fff));
          color: var(--primary-text-color);
          cursor: pointer;
          display: grid;
          place-items: center;
        }
        .refresh ha-icon {
          width: 19px;
          height: 19px;
        }
        .chips {
          display: flex;
          flex-wrap: wrap;
          gap: 8px;
          margin-bottom: 14px;
        }
        .chip {
          display: inline-flex;
          align-items: center;
          gap: 6px;
          max-width: 100%;
          padding: 7px 9px;
          border-radius: 999px;
          background: rgba(127, 127, 127, 0.09);
          border: 1px solid var(--divider-color);
          color: var(--primary-text-color);
          font-size: 12px;
          font-weight: 700;
          line-height: 1.1;
          min-width: 0;
        }
        .chip span {
          min-width: 0;
          overflow: hidden;
          text-overflow: ellipsis;
          white-space: nowrap;
        }
        .chip.warn {
          color: var(--warning-color, #ff9800);
          background: rgba(255, 152, 0, 0.11);
          border-color: rgba(255, 152, 0, 0.35);
        }
        .notice {
          margin: 0 0 14px;
          padding: 10px 12px;
          border-radius: 10px;
          color: var(--secondary-text-color);
          background: rgba(127, 127, 127, 0.08);
          border: 1px solid var(--divider-color);
          font-size: 12px;
          line-height: 1.35;
        }
        .notice.warn {
          color: var(--warning-color, #ff9800);
          background: rgba(255, 152, 0, 0.10);
          border-color: rgba(255, 152, 0, 0.30);
        }
        .reserve-decision strong {
          display: block;
          margin-bottom: 5px;
          color: var(--primary-text-color);
          font-size: 13px;
        }
        .reserve-decision p {
          margin: 5px 0;
          max-width: 72ch;
        }
        .reserve-decision .decision-time {
          color: var(--secondary-text-color);
          font-size: 11px;
        }
        .window-row .reserve-decision {
          grid-column: 1 / -1;
          margin: 0;
        }
        .reserve-detail {
          margin: 0 0 14px;
          color: var(--primary-text-color);
          font-size: 13px;
          line-height: 1.4;
        }
        .reserve-detail summary {
          padding: 8px 0;
          cursor: pointer;
          font-weight: 700;
        }
        .reserve-detail summary:focus-visible {
          outline: 2px solid var(--primary-color);
          outline-offset: 3px;
        }
        .reserve-values {
          display: grid;
          grid-template-columns: minmax(0, 1fr) auto;
          gap: 8px 16px;
          margin: 8px 0;
        }
        .reserve-values dt, .reserve-detail p {
          color: var(--secondary-text-color);
        }
        .reserve-values dd {
          margin: 0;
          font-weight: 700;
          font-variant-numeric: tabular-nums;
        }
        .reserve-detail p {
          margin: 8px 0;
          max-width: 72ch;
        }
        .section-title {
          margin: 16px 0 8px;
          color: var(--secondary-text-color);
          font-size: 12px;
          font-weight: 800;
          letter-spacing: 0;
          text-transform: uppercase;
        }
        .chart-wrap {
          position: relative;
          border-radius: 12px;
          border: 1px solid var(--divider-color);
          background: rgba(127, 127, 127, 0.045);
          overflow: hidden;
          isolation: isolate;
          touch-action: none;
        }
        svg {
          display: block;
          width: 100%;
          height: auto;
          position: relative;
          z-index: 1;
        }
        .chart-tooltip-line {
          position: absolute;
          top: 0;
          bottom: 0;
          width: 1px;
          background: var(--primary-color, #03a9f4);
          opacity: 0;
          pointer-events: none;
          transform: translateX(-0.5px);
          z-index: 2;
        }
        .chart-tooltip {
          position: absolute;
          min-width: 154px;
          max-width: min(260px, calc(100% - 16px));
          padding: 8px 10px;
          border-radius: 8px;
          background: rgba(var(--rgb-card-background-color, 255, 255, 255), 0.22);
          color: var(--primary-text-color);
          box-shadow: 0 8px 22px rgba(0, 0, 0, 0.28);
          border: 1px solid var(--divider-color);
          font-size: 12px;
          line-height: 1.35;
          opacity: 0;
          pointer-events: none;
          transform: translate(-50%, -100%);
          z-index: 4;
        }
        .chart-tooltip-time {
          font-weight: 800;
          margin-bottom: 5px;
        }
        .chart-tooltip-row {
          display: flex;
          align-items: center;
          justify-content: space-between;
          gap: 12px;
          white-space: nowrap;
        }
        .chart-tooltip-name {
          display: inline-flex;
          align-items: center;
          min-width: 0;
          gap: 6px;
          color: var(--secondary-text-color);
        }
        .chart-tooltip-dot {
          width: 7px;
          height: 7px;
          border-radius: 999px;
          flex: 0 0 auto;
        }
        .chart-tooltip-value {
          font-weight: 800;
        }
        .legend {
          display: flex;
          flex-wrap: wrap;
          gap: 8px;
          margin: 10px 0 0;
        }
        .legend-item {
          display: inline-flex;
          align-items: center;
          gap: 6px;
          color: var(--secondary-text-color);
          font-size: 11px;
          font-weight: 700;
          line-height: 1.1;
        }
        .swatch {
          width: 10px;
          height: 10px;
          border-radius: 999px;
          flex: 0 0 auto;
        }
        .battery-windows {
          display: grid;
          gap: 8px;
        }
        .window-row {
          display: grid;
          grid-template-columns: auto minmax(0, 1fr) minmax(86px, auto);
          gap: 10px;
          align-items: center;
          padding: 10px 11px;
          border-radius: 10px;
          border: 1px solid var(--divider-color);
          background: var(--ha-card-background, var(--card-background-color, #fff));
          border-left-width: 4px;
          min-width: 0;
        }
        .window-row.charge {
          border-left-color: #4CAF50;
        }
        .window-row.discharge {
          border-left-color: #FF9800;
        }
        .window-row.export {
          border-left-color: #FFD54F;
        }
        .window-row.price-level {
          border-left-color: #7E57C2;
        }
        .window-pill {
          display: inline-flex;
          align-items: center;
          justify-content: center;
          min-width: 66px;
          padding: 6px 8px;
          border-radius: 999px;
          font-size: 11px;
          font-weight: 900;
          line-height: 1;
          text-transform: uppercase;
          white-space: nowrap;
        }
        .window-row.charge .window-pill {
          color: #2E7D32;
          background: rgba(76, 175, 80, 0.14);
        }
        .window-row.discharge .window-pill {
          color: #EF6C00;
          background: rgba(255, 152, 0, 0.15);
        }
        .window-row.export .window-pill {
          color: #8A6A00;
          background: rgba(255, 213, 79, 0.22);
        }
        .window-row.price-level .window-pill {
          color: #5E35B1;
          background: rgba(126, 87, 194, 0.14);
        }
        .window-row.price-level.conditional {
          border-style: dashed;
        }
        .window-row.price-level.suppressed {
          opacity: 0.72;
        }
        .projection-note {
          margin: 7px 0 10px;
          color: var(--secondary-text-color);
          font-size: 11px;
          line-height: 1.35;
        }
        .window-main {
          min-width: 0;
        }
        .window-time {
          color: var(--primary-text-color);
          font-size: 14px;
          font-weight: 850;
          line-height: 1.2;
          letter-spacing: 0;
          white-space: nowrap;
          overflow: hidden;
          text-overflow: ellipsis;
        }
        .window-meta {
          margin-top: 3px;
          color: var(--secondary-text-color);
          font-size: 11px;
          font-weight: 650;
          line-height: 1.2;
        }
        .window-impact {
          display: flex;
          flex-wrap: wrap;
          gap: 3px 7px;
          margin-top: 4px;
          color: var(--primary-text-color);
          font-size: 11px;
          font-weight: 800;
          line-height: 1.2;
        }
        .window-impact-value {
          white-space: nowrap;
        }
        .window-impact-money {
          color: var(--secondary-text-color);
          white-space: nowrap;
        }
        .actions {
          display: grid;
          gap: 8px;
          max-height: min(58vh, 620px);
          overflow-y: auto;
          padding-right: 2px;
          scrollbar-gutter: stable;
        }
        .action-row {
          display: grid;
          grid-template-columns: minmax(78px, auto) minmax(0, 1fr) minmax(82px, auto) auto;
          gap: 10px;
          align-items: center;
          padding: 9px 10px;
          border-radius: 10px;
          border: 1px solid var(--divider-color);
          background: var(--ha-card-background, var(--card-background-color, #fff));
          min-width: 0;
        }
        .action-time {
          color: var(--secondary-text-color);
          font-size: 12px;
          font-weight: 800;
          white-space: nowrap;
        }
        .action-main {
          min-width: 0;
        }
        .action-label {
          font-size: 14px;
          font-weight: 800;
          line-height: 1.2;
          letter-spacing: 0;
        }
        .action-meta {
          margin-top: 2px;
          color: var(--secondary-text-color);
          font-size: 11px;
          font-weight: 600;
          line-height: 1.2;
        }
        .soc {
          color: var(--primary-text-color);
          font-size: 15px;
          font-weight: 800;
          white-space: nowrap;
        }
        .price-stats {
          min-width: 82px;
          text-align: center;
        }
        .price-avg {
          font-size: 15px;
          font-weight: 900;
          line-height: 1.1;
          letter-spacing: 0;
        }
        .price-minmax {
          display: flex;
          justify-content: center;
          align-items: center;
          gap: 4px;
          margin-top: 3px;
          color: var(--secondary-text-color);
          font-size: 10px;
          font-weight: 800;
          line-height: 1.1;
          white-space: nowrap;
        }
        .price-kind {
          margin-top: 2px;
          color: var(--secondary-text-color);
          font-size: 9px;
          font-weight: 700;
          line-height: 1.1;
          white-space: nowrap;
        }
        .empty {
          padding: 11px 12px;
          border-radius: 10px;
          color: var(--secondary-text-color);
          background: rgba(127, 127, 127, 0.08);
          border: 1px solid var(--divider-color);
          font-size: 13px;
        }
        @media (max-width: 560px) {
          ha-card {
            padding: 13px;
          }
          .header {
            margin-bottom: 10px;
          }
          .title {
            font-size: 17px;
          }
          .action-row {
            grid-template-columns: minmax(0, 1fr) minmax(78px, auto) auto;
          }
          .action-time {
            grid-column: 1 / -1;
          }
          .price-stats {
            min-width: 78px;
          }
          .window-row {
            grid-template-columns: minmax(0, 1fr) minmax(78px, auto);
          }
          .window-pill {
            grid-column: 1 / -1;
            justify-self: start;
            min-width: 0;
          }
        }
      </style>
      <ha-card>
        <div class="header">
          <div>
            <h2 class="title">24-Hour Optimizer Plan</h2>
            <div class="subtitle">${this._escHtml(availability?.blocking ? (availability.label === 'Status unavailable' || availability.label === 'Checking status' ? 'Automatic optimisation status is unavailable' : 'Automatic optimisation is not running') : hasSchedule ? 'Now to next 24 hours from Smart Optimization' : 'Entity fallback while detailed schedule is unavailable')}</div>
          </div>
          <button class="refresh" type="button" title="Refresh optimizer plan" aria-label="Refresh optimizer plan">
            <ha-icon icon="mdi:refresh"></ha-icon>
          </button>
        </div>
        ${this._renderChips(model, priceMeta)}
        ${this._renderNotice(hasSchedule)}
        ${this._renderReserveDetails()}
        <div class="section-title">Planned Battery Windows</div>
        ${this._renderBatteryWindows(batteryWindows, priceMeta)}
        ${!availability?.blocking && model.priceLevelWindows.length ? `
          <div class="section-title">Projected EV Price-Level Windows</div>
          <div class="projection-note">Based on forecast prices and current settings. Actual charging still requires live home, plug, SOC, ownership, charger, battery-safety, and price checks.</div>
          ${this._renderPriceLevelWindows(model.priceLevelWindows, priceMeta)}
        ` : ''}
        ${hasSchedule ? `
          <div class="section-title">SOC and Battery Power</div>
          <div class="chart-wrap soc-power-chart">${this._renderPowerChart(model, compact)}<div class="chart-tooltip-line"></div><div class="chart-tooltip"></div></div>
          ${this._renderLegend(model.powerSeries)}
          ${model.priceSeries.length ? `
            <div class="section-title">Electricity Price (${this._escHtml(priceMeta.minorPriceUnit)})</div>
            <div class="chart-wrap price-chart">${this._renderPriceChart(model, compact, priceMeta)}<div class="chart-tooltip-line"></div><div class="chart-tooltip"></div></div>
            ${this._renderLegend(model.priceSeries, false)}
          ` : ''}
        ` : ''}
        <div class="section-title">24-Hour Action Plan</div>
        ${this._renderActions(actions, model, priceMeta)}
      </ha-card>
    `;

    this.shadowRoot.querySelector('.refresh')?.addEventListener('click', () => this._maybeLoadData(true));
    const reserveDetail = this.shadowRoot.querySelector('.reserve-detail');
    if (reserveDetail) {
      reserveDetail.open = this._reserveDetailsOpen === true;
      reserveDetail.addEventListener('toggle', () => {
        this._reserveDetailsOpen = reserveDetail.open;
      });
    }
    if (hasSchedule) {
      this._attachOptimizerChartTooltip('.soc-power-chart', this._powerTooltipConfig(model, compact));
      if (model.priceSeries.length) {
        this._attachOptimizerChartTooltip('.price-chart', this._priceTooltipConfig(model, compact, priceMeta));
      }
    }
  }

  _buildModel() {
    const data = this._data || {};
    const schedule = data.schedule || {};
    const timestamps = Array.isArray(schedule.timestamps) ? schedule.timestamps : [];
    const soc = Array.isArray(schedule.soc) ? schedule.soc : [];
    const charge = Array.isArray(schedule.charge_w) ? schedule.charge_w : [];
    const discharge = Array.isArray(schedule.discharge_w) ? schedule.discharge_w : [];
    const gridImport = Array.isArray(schedule.grid_import_w) ? schedule.grid_import_w : null;
    const detailed = Array.isArray(schedule.battery_consume_w) && Array.isArray(schedule.battery_export_w);
    const consume = detailed ? schedule.battery_consume_w : [];
    const exportPower = detailed ? schedule.battery_export_w : [];
    const ev = Array.isArray(schedule.ev_charging_w) ? schedule.ev_charging_w : [];
    const evByVehicle = (
      schedule.ev_charging_plan_snapshot_id === schedule.plan_snapshot_id
      && schedule.plan_snapshot_id
      && schedule.ev_charging_by_vehicle_w
      && typeof schedule.ev_charging_by_vehicle_w === 'object'
    ) ? schedule.ev_charging_by_vehicle_w : {};
    const projection = schedule.ev_charging_projection?.schema_version === 1
      ? schedule.ev_charging_projection
      : null;
    const conditionalEv = Array.isArray(projection?.components?.price_level_conditional_cap_w)
      ? projection.components.price_level_conditional_cap_w
      : [];
    const priceLevelWindows = Array.isArray(projection?.windows)
      ? projection.windows.filter(window => {
          const start = Date.parse(window?.start);
          const end = Date.parse(window?.end);
          return window?.source === 'price_level'
            && ['expected', 'conditional', 'suppressed'].includes(window?.classification)
            && Number.isFinite(start)
            && Number.isFinite(end)
            && end > start;
        })
      : [];
    const importPrice = Array.isArray(schedule.import_price) ? schedule.import_price : [];
    const exportPrice = Array.isArray(schedule.export_price) ? schedule.export_price : [];
    const exportValuePrice = Array.isArray(schedule.export_value_price) ? schedule.export_value_price : exportPrice;
    const gridExportLimit = Array.isArray(schedule.grid_export_limit_w)
      ? schedule.grid_export_limit_w
      : [];
    const hasGridExportLimit = gridExportLimit.some(value => (
      value !== null
      && value !== undefined
      && value !== ''
      && Number.isFinite(Number(value))
    ));
    const intervalMinutes = this._intervalMinutes(timestamps);
    const count = Math.min(
      Math.round(24 * 60 / intervalMinutes),
      timestamps.length,
      soc.length,
      charge.length,
      discharge.length,
    );
    const evVehicleColors = ['#5E35B1', '#00897B', '#D81B60', '#546E7A', '#F4511E'];
    const evVehicleSeries = Object.keys(evByVehicle).sort().flatMap((vehicleId, index) => {
      const values = evByVehicle[vehicleId];
      if (!Array.isArray(values) || values.length !== timestamps.length || !values.every(value => Number.isFinite(Number(value)))) {
        return [];
      }
      return [{
        key: `evVehicleKw${index}`,
        values,
        label: `Planned EV: ${vehicleId}`,
        color: evVehicleColors[index % evVehicleColors.length],
        dashed: true,
      }];
    });
    const points = [];
    for (let i = 0; i < count; i++) {
      const gridImportValue = gridImport && i < gridImport.length ? gridImport[i] : null;
      const gridImportKw = (
        gridImportValue !== null
        && gridImportValue !== undefined
        && gridImportValue !== ''
        && Number.isFinite(Number(gridImportValue))
      ) ? this._kw(gridImportValue) : null;
      points.push({
        index: i,
        timestamp: timestamps[i],
        soc: this._percent(soc[i]),
        chargeKw: this._kw(charge[i]),
        dischargeKw: this._kw(discharge[i]),
        gridImportKw,
        consumeKw: detailed ? this._kw(consume[i]) : 0,
        exportKw: detailed ? this._kw(exportPower[i]) : 0,
        evKw: this._kw(ev[i]),
        conditionalEvKw: this._kw(conditionalEv[i]),
        importPrice: this._minorPrice(importPrice[i]),
        exportPrice: this._minorPrice(exportPrice[i]),
        exportValuePrice: this._minorPrice(exportValuePrice[i]),
        gridExportLimitKw: this._kw(gridExportLimit[i]),
      });
      for (const series of evVehicleSeries) {
        points[points.length - 1][series.key] = this._kw(series.values[i]);
      }
    }

    const hasEv = points.some(p => p.evKw > 0);
    const hasPrices = points.some(p => Number.isFinite(p.importPrice)) || points.some(p => Number.isFinite(p.exportPrice));
    const powerSeries = detailed
      ? [
          { key: 'chargeKw', label: 'Charge', color: '#4CAF50' },
          { key: 'consumeKw', label: 'Powering Home', color: '#FF9800' },
          { key: 'exportKw', label: 'Export', color: '#FFD54F' },
        ]
      : [
          { key: 'chargeKw', label: 'Charge', color: '#4CAF50' },
          { key: 'dischargeKw', label: 'Discharge', color: '#FF9800' },
        ];
    if (hasEv) {
      powerSeries.push({ key: 'evKw', label: 'Planned EV load', color: '#7E57C2' });
    }
    for (const series of evVehicleSeries) {
      if (points.some(point => point[series.key] > 0)) {
        powerSeries.push({
          key: series.key,
          label: series.label,
          color: series.color,
          dashed: series.dashed,
        });
      }
    }
    if (points.some(point => point.conditionalEvKw > 0)) {
      powerSeries.push({
        key: 'conditionalEvKw',
        label: 'Conditional Price-Level window',
        color: '#AB8CE4',
        dashed: true,
      });
    }
    if (hasGridExportLimit) {
      powerSeries.push({
        key: 'gridExportLimitKw',
        label: 'Network export limit',
        color: '#EC407A',
      });
    }
    const reserve = this._optimizerReserve(data);
    const idleHold = this._idleHoldReserve(data);
    const conditionalPriceLevelRanges = [];
    for (let i = 0; i < points.length; i++) {
      if (!(Number(points[i]?.conditionalEvKw) > 0)) continue;
      const last = conditionalPriceLevelRanges[conditionalPriceLevelRanges.length - 1];
      if (last && last.end === i - 1) last.end = i;
      else conditionalPriceLevelRanges.push({ start: i, end: i });
    }

    return {
      raw: data,
      points,
      intervalMinutes,
      reservePercent: reserve.percent,
      reserveCalculated: reserve.calculated,
      exportReservePercent: reserve.exportPercent,
      exportReserveCalculated: reserve.exportCalculated,
      idleHoldActive: idleHold.active,
      idleHoldReservePercent: idleHold.percent,
      detailedSchedule: detailed,
      powerSeries,
      priceSeries: hasPrices
        ? [
            { key: 'importPrice', label: 'Import', color: '#FF9800' },
            { key: 'exportPrice', label: 'Export', color: '#4CAF50' },
          ]
        : [],
      demandRanges: this._demandRanges(points, data?.demand_window),
      conditionalPriceLevelRanges,
      priceLevelWindows,
    };
  }

  _renderChips(model, priceMeta) {
    const data = model.raw || {};
    const chips = [];
    const availability = this._optimizerAvailability(data);
    // Name what the optimiser is doing; "Mode" read as the battery's own mode.
    const status = availability?.label || (data.monitoring_mode ? 'Monitoring only' : 'On');
    chips.push(['Optimiser', status.replace(/^\w/, c => c.toUpperCase()), !!availability]);
    if (availability?.blocking) {
      return `<div class="chips">${chips.map(([name, value, warn]) => `
        <div class="chip${warn ? ' warn' : ''}"><span>${this._escHtml(name)}:</span><span>${this._escHtml(value)}</span></div>
      `).join('')}</div>`;
    }
    chips.push(['Now', this._actionLabel(data.current_action_detail || data.current_action || 'idle')]);
    if (data.next_action && data.next_action_time) {
      chips.push(['Next', `${this._actionLabel(data.next_action_detail || data.next_action)} ${this._formatPlanTime(data.next_action_time)}`]);
    }
    if (data.last_optimization) {
      chips.push(['Optimized', this._formatTime(data.last_optimization)]);
    }
    if (Number.isFinite(model.reservePercent)) {
      chips.push(['Software export floor', `${Math.round(model.reservePercent)}%`]);
    }
    if (model.idleHoldActive && Number.isFinite(model.idleHoldReservePercent)) {
      chips.push(['IDLE Hold', `${Math.round(model.idleHoldReservePercent)}%`, true]);
    }
    const breakdown = data.daily_cost_breakdown || {};
    if (Number.isFinite(Number(breakdown.predicted_remaining))) {
      chips.push(['Remaining', this._formatMoney(Number(breakdown.predicted_remaining), priceMeta.displayCurrency)]);
    }
    if (Number.isFinite(Number(data.predicted_savings))) {
      chips.push(['Savings', this._formatMoney(Number(data.predicted_savings), priceMeta.displayCurrency)]);
    }
    const warnings = Array.isArray(data.warnings) ? data.warnings : [];
    if (warnings.length) {
      chips.push(['Warnings', String(warnings.length), true]);
    }
    return `<div class="chips">${chips.map(([name, value, warn]) => `
      <div class="chip${warn ? ' warn' : ''}"><span>${this._escHtml(name)}:</span><span>${this._escHtml(value)}</span></div>
    `).join('')}</div>`;
  }

  _renderNotice(hasSchedule) {
    const availability = this._optimizerAvailability();
    const warnings = Array.isArray(this._data?.warnings) ? this._data.warnings : [];
    const notices = [];
    if (availability) {
      notices.push(`<div class="notice warn">${this._escHtml(availability.message)}</div>`);
    }
    if (warnings.length) {
      const text = warnings.map(w => w?.message || w?.title).filter(Boolean).join(' ');
      notices.push(`<div class="notice warn">${this._escHtml(text)}</div>`);
    }
    if (notices.length) {
      return notices.join('');
    }
    if (!hasSchedule && this._loading) {
      return '<div class="notice">Loading Smart Optimization schedule...</div>';
    }
    if (!hasSchedule) {
      return '<div class="notice">Detailed optimizer schedule is not available yet. Showing planned force windows from Home Assistant entities.</div>';
    }
    return '';
  }

  _optimizerAvailability(data = this._data) {
    if (this._error) {
      return {
        label: 'Status unavailable',
        message: `Unable to refresh optimiser status: ${this._error}. The previous plan may be stale.`,
        blocking: true,
      };
    }
    if (!data) {
      return {
        label: this._loading ? 'Checking status' : 'Status unavailable',
        message: this._loading ? 'Checking Smart Optimization status...' : 'Smart Optimization status is unavailable. Refresh the plan to check again.',
        blocking: true,
      };
    }
    const license = data?.licensing;
    if (license && typeof license === 'object') {
      const denied = license.can_optimize === false;
      if (denied && license.access_state === 'expired') {
        return {
          label: 'Licence expired',
          message: 'HA optimiser access has expired. Open PowerSync integration options → HA optimiser access to restore access, then resume optimisation.',
          blocking: true,
        };
      }
      if (denied && license.access_state === 'installation_revoked') {
        return {
          label: 'Pairing revoked',
          message: 'This HA server pairing was revoked. Open PowerSync integration options → HA optimiser access to pair it again.',
          blocking: true,
        };
      }
      if (license.recovery_pending) {
        return {
          label: 'Recovery pending',
          message: 'Smart Optimization is paused while PowerSync restores its controls. Check HA optimiser access before resuming.',
          blocking: true,
        };
      }
      if (license.requires_resume && (license.would_allow || license.enforcement_mode === 'shadow')) {
        return {
          label: 'Resume required',
          message: 'HA optimiser access is available, but Smart Optimization is paused after an interruption. Open PowerSync integration options → HA optimiser access and choose Resume optimisation.',
          blocking: true,
        };
      }
      if (denied) {
        return {
          label: license.access_state === 'checking' ? 'Checking access' : license.access_state === 'unpaired' ? 'Pairing required' : 'Access unavailable',
          message: license.access_state === 'checking' ? 'Checking HA optimiser access. Refresh the plan or open HA optimiser access to check again.' : 'HA optimiser access is unavailable. Open PowerSync integration options → HA optimiser access to check pairing and access.',
          blocking: true,
        };
      }
    }
    if (data?.enabled === false || data?.status === 'not_configured') {
      return {
        label: 'Disabled in settings',
        message: 'Smart Optimization is disabled in PowerSync settings. Enable it to start a new plan.',
        blocking: true,
      };
    }
    return null;
  }

  _currentExportReserveDecision(data = this._data) {
    const decision = data?.export_reserve_decision;
    if (!decision || typeof decision !== 'object' || Array.isArray(decision) ||
        data.enabled === false || data.monitoring_mode === true || data.is_stale === true ||
        data.optimization_status === 'stale' || this._error) return null;
    if (!['blocked', 'limited', 'unknown'].includes(decision.status) ||
        !['at_floor', 'projected_below_floor', 'insufficient_safe_duration', 'safe_duration_unverified'].includes(decision.reason) ||
        !['self_consumption_accepted', 'export_accepted', 'restore_unconfirmed', 'command_unconfirmed', 'not_requested'].includes(decision.control_outcome)) return null;
    const parseTime = value => typeof value === 'string' ? Date.parse(value) : NaN;
    const evaluated = parseTime(decision.evaluated_at);
    const start = parseTime(decision.slot_start);
    const end = parseTime(decision.slot_end);
    const now = Date.now();
    const interval = Math.max(1, Number(data?.config?.interval_minutes) || 5);
    const staleAfterMs = 3 * interval * 60000;
    if (![evaluated, start, end].every(Number.isFinite) || start >= end ||
        now < start || now >= end || evaluated > now + 30000 || now - evaluated > staleAfterMs) return null;
    const generated = parseTime(decision.plan_generated_at);
    const currentPlan = parseTime(data.last_optimization);
    if (Number.isFinite(currentPlan) && now - currentPlan > staleAfterMs) return null;
    if (Number.isFinite(generated) && Number.isFinite(currentPlan) && generated !== currentPlan) return null;
    if (decision.status === 'limited' &&
        !(Number.isFinite(decision.requested_minutes) && Number.isFinite(decision.allowed_minutes) &&
          decision.allowed_minutes > 0 && decision.allowed_minutes < decision.requested_minutes)) return null;
    return decision;
  }

  _renderExportReserveDecision(decision = this._currentExportReserveDecision()) {
    if (!decision) return '';
    const percent = value => {
      const n = this._optionalReservePercent(value);
      return Number.isFinite(n) ? `${Number(n.toFixed(2))}%` : 'Unknown';
    };
    const soc = percent(decision.current_soc_percent);
    const projected = percent(decision.projected_soc_percent);
    const floor = percent(decision.software_floor_percent);
    const planned = this._data?.planned_current_action === 'discharge' ? 'discharge' : 'export';
    let title;
    let explanation;
    if (decision.status === 'unknown') {
      title = 'Reserve-safe export could not be verified';
      explanation = 'The inputs needed to check a safe discharge duration were unavailable. This does not establish that the reserve was reached.';
    } else if (decision.status === 'limited') {
      title = 'Export duration limited by reserve';
      explanation = `Requested ${decision.requested_minutes} min; allowed ${decision.allowed_minutes} min above the ${floor} software export floor.`;
    } else {
      title = `Planned ${planned} held by reserve`;
      if (decision.reason === 'at_floor') {
        explanation = `Charge was ${soc}, at or below the ${floor} software export floor when checked.`;
      } else if (decision.reason === 'projected_below_floor') {
        const basis = decision.projection_basis === 'full_power_duration' ? 'Full-power estimate' : 'Forecast end-of-slot charge';
        explanation = `${basis}: ${projected}, below the ${floor} software export floor. Charge was ${soc} when checked.`;
      } else {
        explanation = `The full-power command could not run for a complete interval above the ${floor} software export floor. Charge was ${soc} when checked; full-power estimate: ${projected}.`;
      }
    }
    let outcome;
    if (decision.control_outcome === 'restore_unconfirmed') {
      if (decision.status !== 'unknown') title = 'Reserve stop not confirmed';
      outcome = 'Returning to self-consumption was not confirmed. Export may still be active.';
    } else if (decision.control_outcome === 'command_unconfirmed') {
      if (decision.status === 'limited') title = 'Reserve-limited export not confirmed';
      outcome = 'The export command was not confirmed.';
    } else if (decision.control_outcome === 'self_consumption_accepted') {
      outcome = 'Self-consumption accepted. Household use can continue below the software floor, subject to hardware protection.';
    } else if (decision.control_outcome === 'export_accepted') {
      outcome = 'The shorter export command was accepted.';
    } else {
      outcome = 'The control outcome has not been confirmed.';
    }
    return `<div class="notice warn reserve-decision" role="status">
      <strong>${this._escHtml(title)}</strong>
      <p>${this._escHtml(explanation)}</p>
      <p>${this._escHtml(outcome)}</p>
      <div class="decision-time">Checked ${this._escHtml(this._formatTime(decision.evaluated_at))} · ${this._escHtml(this._timeRange(decision.slot_start, decision.slot_end))} · current slot only</div>
    </div>`;
  }

  _renderPowerChart(model, compact) {
    const { W, H, pad, chartW, chartH, powerMax } = this._powerChartMetrics(model, compact);
    const x = (i) => pad.left + (i / Math.max(1, model.points.length - 1)) * chartW;
    const yPower = (value) => pad.top + chartH - this._optimizerPowerRatio(value, powerMax) * chartH;
    const ySoc = (value) => pad.top + chartH - (Math.max(0, Math.min(100, value)) / 100) * chartH;
    let svg = this._chartGrid(W, H, pad, model.points, compact, `${powerMax} kW`);

    for (const range of model.conditionalPriceLevelRanges) {
      const x1 = x(range.start);
      const x2 = x(Math.min(model.points.length - 1, range.end + 1));
      svg += `<rect x="${x1}" y="${pad.top}" width="${Math.max(3, x2 - x1)}" height="${chartH}" fill="#7E57C2" opacity="0.07" stroke="#7E57C2" stroke-width="1" stroke-dasharray="5,4"/>`;
    }

    for (const range of model.demandRanges) {
      const x1 = x(range.start);
      const x2 = x(range.end);
      svg += `<rect x="${x1}" y="${pad.top}" width="${Math.max(2, x2 - x1)}" height="${chartH}" fill="#FF6B6B" opacity="0.11"/>`;
    }

    if (Number.isFinite(model.reservePercent)) {
      const ry = ySoc(model.reservePercent);
      const reserveLabel = 'Software export floor';
      svg += `<rect x="${pad.left}" y="${ry}" width="${chartW}" height="${pad.top + chartH - ry}" fill="#F44336" opacity="0.06"/>`;
      svg += `<line x1="${pad.left}" y1="${ry}" x2="${W - pad.right}" y2="${ry}" stroke="#F44336" stroke-width="1" stroke-dasharray="5,3" opacity="0.75"/>`;
      svg += `<text x="${W - pad.right - 4}" y="${ry - 5}" text-anchor="end" font-size="${compact ? 9 : 10}" fill="#F44336">${this._escSvg(`${reserveLabel} ${Math.round(model.reservePercent)}%`)}</text>`;
    }
    if (model.exportReserveCalculated && Number.isFinite(model.exportReservePercent)) {
      const exportY = ySoc(model.exportReservePercent);
      const exportLabelY = Math.max(pad.top + 11, exportY - 5);
      svg += `<line x1="${pad.left}" y1="${exportY}" x2="${W - pad.right}" y2="${exportY}" stroke="#FF5252" stroke-width="1.4" stroke-dasharray="7,3" opacity="0.9"/>`;
      svg += `<text x="${pad.left + 4}" y="${exportLabelY}" text-anchor="start" font-size="${compact ? 9 : 10}" fill="#FF5252">${this._escSvg(`Export Floor ${Math.round(model.exportReservePercent)}%`)}</text>`;
    }
    if (model.idleHoldActive && Number.isFinite(model.idleHoldReservePercent)) {
      const holdY = ySoc(model.idleHoldReservePercent);
      const labelY = Math.max(pad.top + 11, holdY - 5);
      svg += `<line x1="${pad.left}" y1="${holdY}" x2="${W - pad.right}" y2="${holdY}" stroke="#FF9800" stroke-width="1.4" stroke-dasharray="2,4" opacity="0.9"/>`;
      svg += `<text x="${pad.left + 4}" y="${labelY}" text-anchor="start" font-size="${compact ? 9 : 10}" fill="#FF9800">${this._escSvg(`IDLE Hold ${Math.round(model.idleHoldReservePercent)}%`)}</text>`;
    }

    for (const series of model.powerSeries) {
      svg += `<path d="${this._stepPath(model.points, x, yPower, series.key)}" fill="none" stroke="${series.color}" stroke-width="2.1" stroke-linejoin="round" stroke-linecap="round" opacity="0.9"${series.dashed ? ' stroke-dasharray="6,4"' : ''}/>`;
    }
    svg += `<path d="${this._linePath(model.points, x, ySoc, 'soc')}" fill="none" stroke="#42A5F5" stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round"/>`;

    const conditionalLabel = model.conditionalPriceLevelRanges.length
      ? ' including conditional Price-Level charging windows'
      : '';
    return `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="24-hour optimizer SOC and power chart${conditionalLabel}">${svg}</svg>`;
  }

  _renderPriceChart(model, compact, priceMeta) {
    const { W, H, pad, chartW, chartH, maxPrice } = this._priceChartMetrics(model, compact);
    const x = (i) => pad.left + (i / Math.max(1, model.points.length - 1)) * chartW;
    const y = (value) => pad.top + chartH - (Math.max(0, value) / maxPrice) * chartH;
    let svg = this._chartGrid(W, H, pad, model.points, compact, `${maxPrice} ${priceMeta.minorUnit}`);

    for (const range of model.conditionalPriceLevelRanges) {
      const x1 = x(range.start);
      const x2 = x(Math.min(model.points.length - 1, range.end + 1));
      svg += `<rect x="${x1}" y="${pad.top}" width="${Math.max(3, x2 - x1)}" height="${chartH}" fill="#7E57C2" opacity="0.07" stroke="#7E57C2" stroke-width="1" stroke-dasharray="5,4"/>`;
    }

    for (const range of model.demandRanges) {
      const x1 = x(range.start);
      const x2 = x(range.end);
      svg += `<rect x="${x1}" y="${pad.top}" width="${Math.max(2, x2 - x1)}" height="${chartH}" fill="#FF6B6B" opacity="0.09"/>`;
    }
    for (const series of model.priceSeries) {
      svg += `<path d="${this._stepPath(model.points, x, y, series.key)}" fill="none" stroke="${series.color}" stroke-width="2.05" stroke-linejoin="round" stroke-linecap="round"/>`;
    }

    const conditionalLabel = model.conditionalPriceLevelRanges.length
      ? ' with conditional Price-Level charging windows highlighted'
      : '';
    return `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="24-hour import and export price chart${conditionalLabel}">${svg}</svg>`;
  }

  _powerChartMetrics(model, compact) {
    const W = compact ? 520 : 720;
    const H = compact ? 240 : 270;
    const pad = { top: 18, right: 14, bottom: 34, left: compact ? 44 : 52 };
    const chartW = W - pad.left - pad.right;
    const chartH = H - pad.top - pad.bottom;
    const powerMax = Math.max(4, this._niceCeil(Math.max(
      ...model.points.flatMap(p => model.powerSeries.map(s => p[s.key] || 0)),
    )));
    return { W, H, pad, chartW, chartH, powerMax };
  }

  _optimizerPowerRatio(value, maxValue) {
    const safeMax = Math.max(Number(maxValue) || 0, 1);
    const ratio = Math.max(0, Math.min(1, (Number(value) || 0) / safeMax));
    return Math.pow(ratio, OPTIMIZER_POWER_AXIS_EXPONENT);
  }

  _priceChartMetrics(model, compact) {
    const W = compact ? 520 : 720;
    const H = compact ? 165 : 185;
    const pad = { top: 16, right: 14, bottom: 32, left: compact ? 48 : 58 };
    const chartW = W - pad.left - pad.right;
    const chartH = H - pad.top - pad.bottom;
    const maxPrice = Math.max(10, this._niceCeil(Math.max(
      ...model.points.flatMap(p => model.priceSeries.map(s => Number.isFinite(p[s.key]) ? p[s.key] : 0)),
    )));
    return { W, H, pad, chartW, chartH, maxPrice };
  }

  _powerTooltipConfig(model, compact) {
    const metrics = this._powerChartMetrics(model, compact);
    return {
      ...metrics,
      points: model.points,
      rows: (point) => {
        const rows = [
          { label: 'SOC', color: '#42A5F5', value: `${Math.round(point.soc)}%` },
          ...model.powerSeries.map(series => ({
            label: series.label,
            color: series.color,
            value: `${Number(point[series.key] || 0).toFixed(2)} kW`,
          })),
        ];
        if (Number.isFinite(model.reservePercent)) {
          rows.push({
            label: 'Software export floor',
            color: '#F44336',
            value: `${Math.round(model.reservePercent)}%`,
          });
        }
        if (model.exportReserveCalculated && Number.isFinite(model.exportReservePercent)) {
          rows.push({
            label: 'Export Floor',
            color: '#FF5252',
            value: `${Math.round(model.exportReservePercent)}%`,
          });
        }
        if (model.idleHoldActive && Number.isFinite(model.idleHoldReservePercent)) {
          rows.push({ label: 'IDLE Hold', color: '#FF9800', value: `${Math.round(model.idleHoldReservePercent)}%` });
        }
        return rows;
      },
    };
  }

  _priceTooltipConfig(model, compact, priceMeta) {
    const metrics = this._priceChartMetrics(model, compact);
    return {
      ...metrics,
      points: model.points,
      rows: (point) => [
        ...model.priceSeries.map(series => ({
          label: series.label,
          color: series.color,
          value: this._formatMinorPrice(point[series.key], priceMeta.minorUnit),
        })),
        ...(point.conditionalEvKw > 0 ? [{
          label: 'Price Level',
          color: '#AB8CE4',
          value: `Conditional - up to ${point.conditionalEvKw.toFixed(2)} kW`,
        }] : []),
      ],
    };
  }

  _attachOptimizerChartTooltip(selector, chart) {
    const wrap = this.shadowRoot.querySelector(selector);
    const svg = wrap?.querySelector('svg');
    const line = wrap?.querySelector('.chart-tooltip-line');
    const tooltip = wrap?.querySelector('.chart-tooltip');
    if (!wrap || !svg || !line || !tooltip || !chart?.points?.length) return;

    const hide = () => {
      line.style.opacity = '0';
      tooltip.style.opacity = '0';
    };

    const move = (event) => {
      const rect = svg.getBoundingClientRect();
      if (!rect.width) return;
      const localX = ((event.clientX - rect.left) / rect.width) * chart.W;
      if (localX < chart.pad.left || localX > chart.W - chart.pad.right) {
        hide();
        return;
      }
      const ratio = (localX - chart.pad.left) / Math.max(1, chart.chartW);
      const index = Math.max(0, Math.min(chart.points.length - 1, Math.round(ratio * (chart.points.length - 1))));
      const point = chart.points[index];
      if (!point) {
        hide();
        return;
      }

      const anchorX = chart.pad.left + (index / Math.max(1, chart.points.length - 1)) * chart.chartW;
      const cssX = (anchorX / chart.W) * rect.width;
      const rows = chart.rows(point)
        .filter(row => row && row.value !== '')
        .map(row => `
          <div class="chart-tooltip-row">
            <span class="chart-tooltip-name">
              <span class="chart-tooltip-dot" style="background:${row.color}"></span>
              <span>${this._escHtml(row.label)}</span>
            </span>
            <span class="chart-tooltip-value">${this._escHtml(row.value)}</span>
          </div>
        `).join('');

      tooltip.innerHTML = `
        <div class="chart-tooltip-time">${this._escHtml(this._formatTime(point.timestamp))}</div>
        ${rows}
      `;
      line.style.left = `${cssX}px`;
      line.style.opacity = '0.75';
      tooltip.style.left = `${_clampTooltipLeft(cssX, rect.width, tooltip.offsetWidth)}px`;
      const tooltipBottom = Math.max(34, rect.height - chart.pad.bottom - 8);
      if (tooltip.offsetHeight && tooltipBottom - tooltip.offsetHeight < 8) {
        tooltip.style.transform = 'translate(-50%, 0)';
        tooltip.style.top = '8px';
      } else {
        tooltip.style.transform = 'translate(-50%, -100%)';
        tooltip.style.top = `${tooltipBottom}px`;
      }
      tooltip.style.opacity = '1';
    };

    svg.addEventListener('pointermove', move);
    svg.addEventListener('pointerleave', hide);
    svg.addEventListener('pointercancel', hide);
  }

  _chartGrid(W, H, pad, points, compact, maxLabel) {
    const chartW = W - pad.left - pad.right;
    const chartH = H - pad.top - pad.bottom;
    let svg = `<rect x="${pad.left}" y="${pad.top}" width="${chartW}" height="${chartH}" fill="var(--card-background-color, transparent)" opacity="0.02" stroke="var(--divider-color, #e0e0e0)" stroke-width="0.6" rx="8"/>`;
    for (let i = 0; i <= 4; i++) {
      const y = pad.top + (chartH / 4) * i;
      svg += `<line x1="${pad.left}" y1="${y}" x2="${W - pad.right}" y2="${y}" stroke="var(--divider-color, #e0e0e0)" stroke-width="0.4" stroke-dasharray="4,3" opacity="0.65"/>`;
    }
    svg += `<text x="${pad.left - 4}" y="${pad.top + 4}" text-anchor="end" font-size="${compact ? 9 : 10}" fill="var(--secondary-text-color, #888)">${this._escSvg(maxLabel)}</text>`;
    const labelEvery = Math.max(1, Math.round((6 * 60) / this._intervalMinutes(points.map(p => p.timestamp))));
    for (let i = 0; i < points.length; i += labelEvery) {
      const x = pad.left + (i / Math.max(1, points.length - 1)) * chartW;
      svg += `<line x1="${x}" y1="${pad.top}" x2="${x}" y2="${pad.top + chartH}" stroke="var(--divider-color, #e0e0e0)" stroke-width="0.35" opacity="0.55"/>`;
      svg += `<text x="${x}" y="${H - pad.bottom + 21}" text-anchor="middle" font-size="${compact ? 9 : 10}" fill="var(--secondary-text-color, #888)">${this._escSvg(this._formatOptimizerAxisTime(points[i]?.timestamp))}</text>`;
    }
    return svg;
  }

  _renderLegend(series, includeSoc = true) {
    return `<div class="legend">
      ${includeSoc ? '<div class="legend-item"><span class="swatch" style="background:#42A5F5"></span><span>SOC</span></div>' : ''}
      ${series.map(s => `<div class="legend-item"><span class="swatch" style="${s.dashed ? `background:transparent;border:2px dashed ${s.color};box-sizing:border-box` : `background:${s.color}`}"></span><span>${this._escHtml(s.label)}</span></div>`).join('')}
    </div>`;
  }

  _exportReserveDecisionForWindow(window, decision = this._currentExportReserveDecision()) {
    if (!decision || !['export', 'discharge'].includes(window?.action)) return null;
    const now = Date.now();
    const slotStart = Date.parse(decision.slot_start);
    const slotEnd = Date.parse(decision.slot_end);
    const segments = Array.isArray(window.segments) ? window.segments : [window];
    // Merged windows can span gaps. Only an active segment can own the current
    // decision; later segments retain their planned status.
    return segments.some(segment => {
      const start = Date.parse(segment.timestamp);
      const end = Date.parse(segment.end_time);
      return Number.isFinite(start) && Number.isFinite(end) &&
        now >= start && now < end && start < slotEnd && end > slotStart;
    }) ? decision : null;
  }

  _renderBatteryWindows(windows, priceMeta) {
    const visibleWindows = windows.slice(0, 8);
    const decision = this._currentExportReserveDecision();
    const decisionWindow = visibleWindows.find(window => this._exportReserveDecisionForWindow(window, decision));
    // Keep current evidence available beside this section if its planned row is
    // missing, rather than attributing it to an unrelated future window.
    const fallbackNotice = decisionWindow ? '' : this._renderExportReserveDecision(decision);
    if (!windows.length) {
      return `${fallbackNotice}<div class="empty">No planned charge, discharge, or export windows in the next 24 hours.</div>`;
    }
    return `${fallbackNotice}<div class="battery-windows">${visibleWindows.map(window => {
      const info = this._actionInfo(window.action);
      const durationLabel = window.spanDurationMinutes > window.durationMinutes
        ? `${this._formatDuration(window.durationMinutes)} active / ${this._formatDuration(window.spanDurationMinutes)} span`
        : this._formatDuration(window.durationMinutes);
      const meta = [
        durationLabel,
        window.socLabel,
        window.power_w > 0 ? this._formatPower(window.power_w) : '',
      ].filter(Boolean).join(' - ');
      return `
        <div class="window-row ${this._escHtml(window.action)}">
          <div class="window-pill">${this._escHtml(info.shortLabel || info.label)}</div>
          <div class="window-main">
            <div class="window-time">${this._escHtml(this._timeRange(window.timestamp, window.end_time))}</div>
            ${meta ? `<div class="window-meta">${this._escHtml(meta)}</div>` : ''}
            ${this._renderWindowImpact(window.energyValue, window.action, priceMeta)}
          </div>
          ${this._renderActionPriceStats(window.priceStats, window.action, priceMeta)}
          ${window === decisionWindow ? this._renderExportReserveDecision(decision) : ''}
        </div>
      `;
    }).join('')}${windows.length > 8 ? `<div class="empty">+${windows.length - 8} more battery window${windows.length - 8 === 1 ? '' : 's'}</div>` : ''}</div>`;
  }

  _renderPriceLevelWindows(windows, priceMeta) {
    if (!windows.length) return '';
    return `<div class="battery-windows">${windows.slice(0, 10).map(window => {
      const classification = window.classification || 'conditional';
      const badge = classification === 'expected'
        ? 'Expected recovery load'
        : (classification === 'suppressed' ? 'Suppressed' : 'Conditional - may charge');
      const trigger = window.trigger === 'opportunity' ? 'Opportunity' : 'Recovery';
      const expectedWh = Number(window.expected_energy_wh);
      const powerW = Number(window.power_cap_w);
      const energyPower = classification === 'expected' && Number.isFinite(expectedWh) && expectedWh > 0
        ? `${(expectedWh / 1000).toFixed(2)} kWh expected${powerW > 0 ? ` at ${this._formatPower(powerW)}` : ''}`
        : (powerW > 0 ? `up to ${this._formatPower(powerW)}` : 'live charger limit');
      const threshold = Number(window.price_threshold_cents);
      const details = [
        window.display_name,
        trigger,
        Number.isFinite(threshold) ? `<= ${this._formatMinorPrice(threshold, priceMeta.minorUnit)}` : '',
        energyPower,
        window.blocking_reason || '',
      ].filter(Boolean).join(' - ');
      return `
        <div class="window-row price-level ${this._escHtml(classification)}">
          <div class="window-pill">${this._escHtml(badge)}</div>
          <div class="window-main">
            <div class="window-time">${this._escHtml(this._timeRange(window.start, window.end))}</div>
            <div class="window-meta">${this._escHtml(details)}</div>
          </div>
        </div>
      `;
    }).join('')}${windows.length > 10 ? `<div class="empty">+${windows.length - 10} more Price-Level window${windows.length - 10 === 1 ? '' : 's'}</div>` : ''}</div>`;
  }

  _renderActions(actions, model, priceMeta) {
    if (!actions.length) {
      return '<div class="empty">No optimizer actions scheduled in the next 24 hours.</div>';
    }
    return `<div class="actions">${actions.map(action => {
      const info = this._actionInfo(action.action);
      const priceStats = this._priceStatsForAction(action, model);
      const power = Number(action.power_w || 0);
      const meta = [
        power > 0 ? this._formatPower(power) : '',
        action.source === 'fallback' ? 'entity fallback' : '',
      ].filter(Boolean).join(' - ');
      const socValue = Number(action.soc);
      const soc = Number.isFinite(socValue) ? `${Math.round(this._percent(socValue))}%` : '';
      return `
        <div class="action-row">
          <div class="action-time">${this._escHtml(this._timeRange(action.timestamp, action.end_time))}</div>
          <div class="action-main">
            <div class="action-label" style="color:${info.color}">${this._escHtml(info.label)}</div>
            ${meta ? `<div class="action-meta">${this._escHtml(meta)}</div>` : ''}
          </div>
          ${this._renderActionPriceStats(priceStats, action.action, priceMeta)}
          <div class="soc">${this._escHtml(soc)}</div>
        </div>
      `;
    }).join('')}</div>`;
  }

  _renderActionPriceStats(stats, action, priceMeta) {
    if (!stats) return '<div class="price-stats"></div>';
    const avgColor = this._priceAvgColor(stats.avg, action);
    return `
      <div class="price-stats">
        <div class="price-avg" style="color:${avgColor}">${this._escHtml(this._formatMinorPrice(stats.avg, priceMeta.minorUnit))}</div>
        <div class="price-minmax">
          <span style="color:#4CAF50">${this._escHtml(this._formatMinorPrice(stats.min, priceMeta.minorUnit))}</span>
          <span style="opacity:0.45">|</span>
          <span style="color:#F44336">${this._escHtml(this._formatMinorPrice(stats.max, priceMeta.minorUnit))}</span>
        </div>
        <div class="price-kind">${this._escHtml(stats.kind)} avg min max</div>
      </div>
    `;
  }

  _priceStatsForAction(action, model) {
    if (!action?.timestamp || !model?.points?.length) return null;
    return this._priceStatsForSegments([action], action.action, model);
  }

  _priceStatsForSegments(segments, action, model) {
    if (!Array.isArray(segments) || !segments.length || !model?.points?.length) return null;
    const useExport = action === 'discharge' || action === 'export' || action === 'solar_export';
    const key = useExport ? 'exportValuePrice' : 'importPrice';
    const values = [];
    for (const segment of segments) {
      const start = Date.parse(segment?.timestamp);
      const end = Date.parse(segment?.end_time || segment?.timestamp);
      if (!Number.isFinite(start)) continue;
      const safeEnd = Number.isFinite(end) && end > start
        ? end
        : start + (model.intervalMinutes || 5) * 60000;
      values.push(...model.points
        .filter(point => {
          const ts = Date.parse(point.timestamp);
          return Number.isFinite(ts) && ts >= start && ts < safeEnd;
        })
        .map(point => point[key] ?? (useExport ? point.exportPrice : point.importPrice))
        .filter(value => Number.isFinite(value)));
    }
    if (!values.length) return null;
    return {
      kind: useExport ? 'export' : 'import',
      min: Math.min(...values),
      max: Math.max(...values),
      avg: values.reduce((sum, value) => sum + value, 0) / values.length,
    };
  }

  _renderWindowImpact(stats, action, priceMeta) {
    if (!stats || !Number.isFinite(stats.energyKwh) || stats.energyKwh <= 0) return '';
    const valueLabel = action === 'charge' ? 'Est. cost' : 'Est. earnings';
    const money = Number.isFinite(stats.value)
      ? `<span class="window-impact-money">${this._escHtml(`${valueLabel} ${this._formatMoney(stats.value, priceMeta.displayCurrency)}`)}</span>`
      : '';
    return `
      <div class="window-impact">
        <span class="window-impact-value">${this._escHtml(this._formatEnergy(stats.energyKwh))}</span>
        ${money}
      </div>
    `;
  }

  _energyValueForSegments(segments, action, model) {
    if (!Array.isArray(segments) || !segments.length || !model?.points?.length) return null;
    const powerKey = action === 'charge'
      ? 'chargeKw'
      : (model.detailedSchedule ? 'exportKw' : 'dischargeKw');
    const priceKey = action === 'charge' ? 'importPrice' : 'exportValuePrice';
    const intervalMs = Math.max(1, Number(model.intervalMinutes) || 5) * 60000;
    const ranges = segments.map(segment => {
      const start = Date.parse(segment?.timestamp);
      const parsedEnd = Date.parse(segment?.end_time || segment?.timestamp);
      const end = Number.isFinite(parsedEnd) && parsedEnd > start ? parsedEnd : start + intervalMs;
      return { start, end };
    }).filter(range => Number.isFinite(range.start) && Number.isFinite(range.end));
    if (!ranges.length) return null;

    let energyKwh = 0;
    let value = 0;
    let hasPrice = false;
    for (const point of model.points) {
      const pointStart = Date.parse(point.timestamp);
      if (!Number.isFinite(pointStart)) continue;
      const pointEnd = pointStart + intervalMs;
      const overlapMs = Math.min(intervalMs, ranges.reduce((total, range) => (
        total + Math.max(0, Math.min(pointEnd, range.end) - Math.max(pointStart, range.start))
      ), 0));
      if (overlapMs <= 0) continue;
      let powerKw = Math.max(0, Number(point[powerKey]) || 0);
      const hasGridImport = point.gridImportKw !== null && point.gridImportKw !== undefined;
      const gridImportKw = hasGridImport ? Number(point.gridImportKw) : NaN;
      if (action === 'charge' && Number.isFinite(gridImportKw)) {
        // Charge power can be supplied by both forecast solar and the grid.
        // Attribute only the grid-backed share to the paid energy/cost shown
        // on the dashboard, matching runtime grid-charge accounting.
        powerKw = Math.min(powerKw, Math.max(0, gridImportKw));
      }
      const intervalEnergyKwh = powerKw * overlapMs / 3600000;
      energyKwh += intervalEnergyKwh;
      const minorPrice = Number(point[priceKey] ?? (action === 'charge' ? point.importPrice : point.exportPrice));
      if (Number.isFinite(minorPrice)) {
        value += intervalEnergyKwh * minorPrice / 100;
        hasPrice = true;
      }
    }
    if (energyKwh <= 0) return null;
    return { energyKwh, value: hasPrice ? value : NaN };
  }

  _actionRangesFromApi() {
    const actions = Array.isArray(this._data?.next_actions) ? this._data.next_actions : [];
    return actions
      .filter(action => action?.timestamp)
      .map(action => ({
        ...action,
        action: action.action_detail || action.action,
      }));
  }

  _fallbackActionRanges() {
    const ranges = [];
    const pushWindows = (entityId, fallbackAction) => {
      const windows = this._hass?.states?.[entityId]?.attributes?.windows;
      if (!Array.isArray(windows)) return;
      for (const window of windows) {
        if (!window?.start_time || !window?.end_time) continue;
        ranges.push({
          action: window.action || fallbackAction,
          timestamp: window.start_time,
          end_time: window.end_time,
          power_w: window.power_w,
          soc: window.soc,
          source: 'fallback',
        });
      }
    };
    pushWindows(this._config.forceChargeEntity, 'charge');
    pushWindows(this._config.forceDischargeEntity, 'discharge');
    return ranges.sort((a, b) => Date.parse(a.timestamp) - Date.parse(b.timestamp));
  }

  _batteryWindowsFromActions(actions, model) {
    const windows = (actions || [])
      .filter(action => this._isBatteryWindowAction(action?.action))
      .map(action => ({
        ...action,
        durationMinutes: this._durationMinutes(action.timestamp, action.end_time, model.intervalMinutes),
        spanDurationMinutes: this._durationMinutes(action.timestamp, action.end_time, model.intervalMinutes),
        socLabel: this._socRangeForAction(action, model),
        priceStats: this._priceStatsForAction(action, model),
        energyValue: this._energyValueForSegments([action], action.action, model),
      }));
    return this._mergeBatteryWindowRanges(windows, model);
  }

  _isBatteryWindowAction(action) {
    return action === 'charge' || action === 'discharge' || action === 'export';
  }

  _mergeBatteryWindowRanges(windows, model) {
    const merged = [];
    for (const window of windows || []) {
      const start = Date.parse(window.timestamp);
      const duration = this._durationMinutes(window.timestamp, window.end_time, model.intervalMinutes);
      const segment = { timestamp: window.timestamp, end_time: window.end_time || window.timestamp };
      const previous = merged[merged.length - 1];
      const previousEnd = Date.parse(previous?.end_time || '');
      const gapMinutes = Number.isFinite(start) && Number.isFinite(previousEnd)
        ? (start - previousEnd) / 60000
        : Infinity;
      if (
        previous
        && previous.action === window.action
        && gapMinutes >= 0
        && gapMinutes <= BATTERY_WINDOW_MERGE_GAP_MINUTES
      ) {
        previous.end_time = window.end_time;
        previous.soc = window.soc;
        previous.power_w = Math.max(Number(previous.power_w || 0), Number(window.power_w || 0));
        previous.durationMinutes += duration;
        previous.spanDurationMinutes = this._durationMinutes(previous.timestamp, previous.end_time, model.intervalMinutes);
        previous.segments.push(segment);
        previous.socLabel = this._socRangeForAction(previous, model);
        previous.priceStats = this._priceStatsForSegments(previous.segments, previous.action, model);
        previous.energyValue = this._energyValueForSegments(previous.segments, previous.action, model);
      } else {
        merged.push({
          ...window,
          durationMinutes: duration,
          spanDurationMinutes: duration,
          segments: [segment],
          priceStats: this._priceStatsForSegments([segment], window.action, model) || window.priceStats,
          energyValue: this._energyValueForSegments([segment], window.action, model) || window.energyValue,
        });
      }
    }
    return merged;
  }

  _durationMinutes(startValue, endValue, fallbackMinutes = 5) {
    const start = Date.parse(startValue);
    const end = Date.parse(endValue);
    if (Number.isFinite(start) && Number.isFinite(end) && end > start) {
      return Math.round((end - start) / 60000);
    }
    return Number.isFinite(Number(fallbackMinutes)) ? Number(fallbackMinutes) : 5;
  }

  _socRangeForAction(action, model) {
    const start = Date.parse(action?.timestamp);
    const end = Date.parse(action?.end_time || action?.timestamp);
    const points = (model?.points || []).filter(point => {
      const ts = Date.parse(point.timestamp);
      return Number.isFinite(ts) && Number.isFinite(start) && ts >= start && (!Number.isFinite(end) || ts < end);
    });
    const values = points.map(point => Number(point.soc)).filter(Number.isFinite);
    if (!values.length) {
      const fallback = Number(action?.soc);
      return Number.isFinite(fallback) ? `${Math.round(this._percent(fallback))}% SOC` : '';
    }
    const first = Math.round(values[0]);
    const last = Math.round(values[values.length - 1]);
    return first === last ? `${first}% SOC` : `${first}% -> ${last}% SOC`;
  }

  _demandRanges(points, demandWindow) {
    if (!demandWindow?.start_time || !demandWindow?.end_time || !points.length) return [];
    const start = this._clockMinutes(demandWindow.start_time);
    const end = this._clockMinutes(demandWindow.end_time);
    if (!Number.isFinite(start) || !Number.isFinite(end)) return [];
    const ranges = [];
    for (let i = 0; i < points.length; i++) {
      const current = this._timestampClockMinutes(points[i].timestamp);
      const inWindow = end <= start ? current >= start || current < end : current >= start && current < end;
      if (!inWindow) continue;
      const last = ranges[ranges.length - 1];
      if (last && last.end === i - 1) last.end = i;
      else ranges.push({ start: i, end: i });
    }
    return ranges;
  }

  _valueRanges(points, key) {
    const ranges = [];
    for (let i = 0; i < (points || []).length; i++) {
      if (!(Number(points[i]?.[key]) > 0)) continue;
      const last = ranges[ranges.length - 1];
      if (last && last.end === i - 1) last.end = i;
      else ranges.push({ start: i, end: i });
    }
    return ranges;
  }

  _linePath(points, xScale, yScale, key) {
    return points.map((point, index) => {
      const x = xScale(index);
      const y = yScale(point[key]);
      return `${index === 0 ? 'M' : 'L'}${x},${y}`;
    }).join('');
  }

  _stepPath(points, xScale, yScale, key) {
    let path = '';
    let drawing = false;
    for (let i = 0; i < points.length; i++) {
      if (!Number.isFinite(points[i][key])) {
        drawing = false;
        continue;
      }
      const x = xScale(i);
      const y = yScale(points[i][key]);
      if (!drawing) {
        path += `M${x},${y}`;
        drawing = true;
      }
      else path += `H${x}V${y}`;
    }
    return path;
  }

  _intervalMinutes(timestamps) {
    if (Array.isArray(timestamps) && timestamps.length > 1) {
      const first = Date.parse(timestamps[0]);
      const second = Date.parse(timestamps[1]);
      const delta = (second - first) / 60000;
      if (Number.isFinite(delta) && delta > 0) return delta;
    }
    if (Array.isArray(timestamps) && timestamps.length > 300) {
      return (48 * 60) / timestamps.length;
    }
    return 5;
  }

  _percent(value) {
    const n = Number(value);
    if (!Number.isFinite(n)) return 0;
    return n <= 1 ? n * 100 : n;
  }

  _kw(value) {
    const n = Number(value);
    return Number.isFinite(n) && n > 0 ? n / 1000 : 0;
  }

  _minorPrice(value) {
    const n = Number(value);
    return Number.isFinite(n) ? n * 100 : NaN;
  }

  _reservePercent(value) {
    const n = Number(value);
    if (!Number.isFinite(n)) return NaN;
    return n <= 1 ? n * 100 : n;
  }

  _optimizerReserve(data) {
    const reserve = this._reserveDetails(data);
    return {
      percent: reserve.activePercent,
      calculated: reserve.autoApplyEnabled === true,
      exportPercent: NaN,
      exportCalculated: false,
    };
  }

  _reserveDetails(data = this._data) {
    const recommendation = data?.reserve_recommendation || {};
    const normalized = data?.reserve_visibility;
    const hasNormalized = data != null && Object.prototype.hasOwnProperty.call(data, 'reserve_visibility');
    const autoApplyValue = hasNormalized ? normalized?.auto_apply_enabled : [
      data?.auto_apply_reserve_enabled,
      data?.config?.auto_apply_reserve_enabled,
      recommendation.auto_apply_enabled,
    ].find(value => typeof value === 'boolean');
    const autoApplyEnabled = typeof autoApplyValue === 'boolean' ? autoApplyValue : null;
    const activePercent = hasNormalized
      ? this._optionalReservePercent(normalized?.active_software_floor_percent)
      : this._optionalReservePercent(data?.config?.backup_reserve ?? data?.backup_reserve, true);
    let manualPercent = hasNormalized
      ? this._optionalReservePercent(normalized?.manual_minimum_percent)
      : this._optionalReservePercent(data?.manual_backup_reserve ?? data?.config?.manual_backup_reserve, true);
    if (!hasNormalized && !Number.isFinite(manualPercent)) {
      manualPercent = this._optionalReservePercent(recommendation.manual_optimizer_reserve_percent);
      if (!Number.isFinite(manualPercent) && autoApplyEnabled === false) manualPercent = activePercent;
    }
    const recommendedPercent = this._optionalReservePercent(hasNormalized
      ? normalized?.recommended_percent : recommendation.suggested_optimizer_reserve_percent);
    // Both legacy hardware fields can turn an unknown reserve into zero.
    // Require the normalized baseline's quality before displaying a value.
    const hardwarePercent = hasNormalized && normalized?.hardware_value_quality === 'saved_baseline'
      ? this._optionalReservePercent(normalized?.hardware_baseline_percent) : NaN;
    const updatedAt = hasNormalized ? normalized?.forecast_updated_at : data?.last_optimization;
    const updatedMs = typeof updatedAt === 'string' ? Date.parse(updatedAt) : NaN;
    let forecastQuality = hasNormalized ? normalized?.forecast_quality : 'current';
    if (!Number.isFinite(recommendedPercent) || !Number.isFinite(updatedMs) ||
        !['current', 'stale'].includes(forecastQuality)) {
      forecastQuality = 'unavailable';
    } else {
      const interval = Math.max(1, Number(data?.config?.interval_minutes) || 5);
      if (this._error || Date.now() - updatedMs > 3 * interval * 60000) forecastQuality = 'stale';
    }
    return {
      activePercent, manualPercent, recommendedPercent, hardwarePercent,
      autoApplyEnabled, forecastQuality, updatedAt: Number.isFinite(updatedMs) ? updatedAt : null,
    };
  }

  _optionalReservePercent(value, ratio = false) {
    if ((typeof value !== 'number' && typeof value !== 'string') || String(value).trim() === '') return NaN;
    const percent = Number(value) * (ratio ? 100 : 1);
    return Number.isFinite(percent) && percent >= 0 && percent <= 100 ? percent : NaN;
  }

  _renderReserveDetails() {
    const reserve = this._reserveDetails();
    const percent = value => Number.isFinite(value) ? `${Math.round(value)}%` : 'Unknown';
    const autoApply = reserve.autoApplyEnabled === null
      ? 'Auto-Apply status is unknown.' : `Auto-Apply is ${reserve.autoApplyEnabled ? 'on' : 'off'}.`;
    let forecast = 'Forecast recommendation unavailable.';
    if (reserve.updatedAt) {
      const updated = new Date(reserve.updatedAt).toLocaleString(this._hass?.locale?.language, {
        timeZone: this._hass?.config?.time_zone,
        month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', timeZoneName: 'short',
      });
      forecast = reserve.forecastQuality === 'stale'
        ? `Forecast recommendation is stale. Last updated ${updated}.`
        : reserve.forecastQuality === 'current'
          ? `Forecast recommendation updated ${updated}.`
          : `Forecast recommendation unavailable. Last plan update ${updated}.`;
    }
    return `<details class="reserve-detail">
      <summary>Reserve details${reserve.forecastQuality === 'stale' ? ' — forecast stale' : ''}</summary>
      <dl class="reserve-values">
        <dt>Manual minimum</dt><dd>${percent(reserve.manualPercent)}</dd>
        <dt>Forecast recommendation</dt><dd>${percent(reserve.recommendedPercent)}</dd>
        <dt>Active software export floor</dt><dd>${percent(reserve.activePercent)}</dd>
        <dt>Hardware reserve (saved baseline)</dt><dd>${percent(reserve.hardwarePercent)}</dd>
      </dl>
      <p>${autoApply} The software floor protects intentional battery export; household consumption can continue below it, subject to hardware protection.</p>
      <p>The saved hardware baseline is not a verified current readback.</p>
      <p>${this._escHtml(forecast)}</p>
    </details>`;
  }

  _idleHoldReserve(data) {
    const active = data?.idle_hold_active === true || data?.config?.idle_hold_active === true;
    const rawPercent = this._reservePercent(
      data?.idle_hold_reserve_percent ??
      data?.config?.idle_hold_reserve_percent ??
      data?.idle_hold_reserve ??
      data?.config?.idle_hold_reserve
    );
    return {
      active,
      percent: active && Number.isFinite(rawPercent)
        ? Math.max(0, Math.min(100, rawPercent))
        : NaN,
    };
  }

  _clampedPercent(value) {
    const n = Number(value);
    if (!Number.isFinite(n)) return NaN;
    return Math.max(0, Math.min(100, n));
  }

  _niceCeil(value) {
    const n = Number(value);
    if (!Number.isFinite(n) || n <= 0) return 1;
    if (n <= 4) return 4;
    if (n <= 8) return 8;
    if (n <= 12) return 12;
    if (n <= 20) return 20;
    if (n <= 40) return 40;
    return Math.ceil(n / 20) * 20;
  }

  _actionInfo(action) {
    const map = {
      idle: { label: 'Idle', shortLabel: 'Idle', color: 'var(--secondary-text-color, #888)' },
      charge: { label: 'Charging', shortLabel: 'Charge', color: '#4CAF50' },
      discharge: { label: 'Discharging', shortLabel: 'Discharge', color: '#FF9800' },
      consume: { label: 'Powering Home', shortLabel: 'Home', color: '#FF9800' },
      export: { label: 'Exporting', shortLabel: 'Export', color: '#FFD54F' },
      solar_export: { label: 'Solar Export', shortLabel: 'Solar', color: '#26C6DA' },
      self_consumption: { label: 'Self Consumption', shortLabel: 'Self', color: '#42A5F5' },
    };
    return map[action] || map.idle;
  }

  _actionLabel(action) {
    return this._actionInfo(action).label;
  }

  _formatPower(watts) {
    const value = Number(watts || 0);
    if (Math.abs(value) >= 1000) return `${(Math.abs(value) / 1000).toFixed(1)} kW`;
    return `${Math.round(Math.abs(value))} W`;
  }

  _formatEnergy(kwh) {
    const value = Number(kwh);
    if (!Number.isFinite(value)) return '';
    const decimals = Math.abs(value) >= 10 ? 1 : 2;
    return `${value.toFixed(decimals)} kWh`;
  }

  _formatDuration(minutes) {
    const value = Number(minutes || 0);
    if (!Number.isFinite(value) || value <= 0) return '';
    if (value < 60) return `${Math.round(value)} min`;
    const hours = Math.floor(value / 60);
    const mins = Math.round(value % 60);
    return mins ? `${hours}h ${mins}m` : `${hours}h`;
  }

  _formatMinorPrice(value, minorUnit) {
    const n = Number(value);
    if (!Number.isFinite(n)) return '--';
    return `${n.toFixed(2)}${minorUnit || ''}`;
  }

  _priceAvgColor(value, action) {
    const n = Number(value);
    if (!Number.isFinite(n)) return 'var(--secondary-text-color, #888)';
    if (action === 'discharge' || action === 'export' || action === 'solar_export') {
      if (n >= 20) return '#4CAF50';
      if (n >= 10) return '#FBC02D';
      if (n >= 0) return '#FF9800';
      return '#F44336';
    }
    if (n <= 10) return '#4CAF50';
    if (n <= 25) return '#FBC02D';
    if (n <= 40) return '#FF9800';
    return '#F44336';
  }

  _formatMoney(value, currency) {
    const amount = Number(value);
    if (!Number.isFinite(amount)) return '--';
    try {
      if (typeof Intl === 'undefined' || !Intl.NumberFormat) throw new Error('Intl unavailable');
      return new Intl.NumberFormat(undefined, { style: 'currency', currency: currency || 'AUD' }).format(amount);
    } catch (_) {
      return `${currency || 'AUD'} ${amount.toFixed(2)}`;
    }
  }

  _formatTime(value) {
    if (!value) return '--:--';
    const text = String(value);
    if (text.length >= 16 && text[10] === 'T') return text.substring(11, 16);
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return '--:--';
    return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  }

  _formatOptimizerAxisTime(value) {
    const text = String(value || '');
    const match = text.match(/(?:^|T)(\d{2}):(\d{2})(?::|$)/);
    if (!match) return '--:--';
    const hour = Number(match[1]);
    const minute = Number(match[2]);
    if (!Number.isInteger(hour) || hour < 0 || hour > 23 ||
        !Number.isInteger(minute) || minute < 0 || minute > 59) {
      return '--:--';
    }
    const suffix = hour < 12 ? 'AM' : 'PM';
    const displayHour = hour % 12 || 12;
    return `${displayHour}:${String(minute).padStart(2, '0')} ${suffix}`;
  }

  _planDayOffset(value) {
    const anchor = this._data?.schedule?.timestamps?.[0];
    const parseDate = (candidate) => {
      const match = String(candidate || '').match(/^(\d{4})-(\d{2})-(\d{2})T/);
      return match
        ? Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3]))
        : NaN;
    };
    const anchorDay = parseDate(anchor);
    const valueDay = parseDate(value);
    return Number.isFinite(anchorDay) && Number.isFinite(valueDay)
      ? Math.round((valueDay - anchorDay) / 86400000)
      : NaN;
  }

  _formatPlanTime(value) {
    const time = this._formatTime(value);
    const dayOffset = this._planDayOffset(value);
    if (!Number.isFinite(dayOffset) || dayOffset === 0) return time;
    if (dayOffset === 1) return `Tomorrow ${time}`;
    if (dayOffset === -1) return `Yesterday ${time}`;
    const date = String(value || '').substring(0, 10);
    return date ? `${date} ${time}` : time;
  }

  _timeRange(start, end) {
    const startOffset = this._planDayOffset(start);
    const endOffset = this._planDayOffset(end);
    const startText = this._formatPlanTime(start);
    const endText = Number.isFinite(startOffset) && startOffset === endOffset
      ? this._formatTime(end)
      : this._formatPlanTime(end);
    return endText && endText !== '--:--' && endText !== startText ? `${startText} - ${endText}` : startText;
  }

  _clockMinutes(value) {
    const [hours, minutes] = String(value || '').split(':').map(Number);
    if (!Number.isFinite(hours)) return NaN;
    return hours * 60 + (Number.isFinite(minutes) ? minutes : 0);
  }

  _timestampClockMinutes(value) {
    const text = String(value || '');
    if (text.length >= 16 && text[10] === 'T') {
      return Number(text.substring(11, 13)) * 60 + Number(text.substring(14, 16));
    }
    const date = new Date(text);
    if (Number.isNaN(date.getTime())) return 0;
    return date.getHours() * 60 + date.getMinutes();
  }

  _title(value) {
    return String(value || '').replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase());
  }

  _escHtml(value) {
    return String(value ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  _escSvg(value) {
    return this._escHtml(value);
  }
}

if (!customElements.get('power-sync-optimization-plan')) {
  customElements.define('power-sync-optimization-plan', PowerSyncOptimizationPlan);
}

class PowerSyncAIPlanExplanation extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: 'open' });
    this._config = {};
    this._hass = null;
    this._state = 'initial';
    this._summary = null;
    this._meta = {};
    this._errorCode = null;
    this._statusRequested = false;
    this._statusToken = 0;
    this._requestToken = 0;
    this._connected = false;
    this._expanded = true;
    this._detailsExpanded = false;
    this._forecastWindowsExpanded = false;
    this._connectionRequested = false;
    this._connectionOpen = false;
    this._connectionTouched = false;
    this._connectionBusy = false;
    this._connectionActionName = null;
    this._connectionRequests = new Set();
    this._connectionTimeoutMs = 90000;
    this._activity = [];
    this._connectionError = null;
    this._connectionUncertain = false;
    this._connectionUncertainAction = null;
    this._disconnectWarning = false;
    this._disconnectWarningAcknowledged = false;
    this._connectionToken = 0;
    this._chatgpt = null;
    this._aiSettings = {};
    this._settingsTouched = new Set();
    this._login = null;
    this._callbackUrl = '';
    this._apiKey = '';
    this._apiModel = '';
    this._showApiKey = false;
    this._models = [];
    this._selectedProvider = null;
    this._providerTouched = false;
    this._localEndpoint = '';
    this._localModel = '';
    this._openrouterModel = '';
  }

  setConfig(config) {
    this._config = config || {};
    this._render();
  }

  set hass(hass) {
    const adminChanged = !!this._hass?.user?.is_admin !== !!hass?.user?.is_admin;
    const userChanged = this._hass?.user?.id !== hass?.user?.id;
    this._hass = hass;
    if (adminChanged || userChanged) {
      this._invalidateSummaryRequests();
      ++this._connectionToken;
      this._connectionBusy = false;
      this._connectionActionName = null;
      this._cancelConnectionRequests();
      this._activity = [];
      this._selectedProvider = null;
      this._providerTouched = false;
      this._aiSettings = {};
      this._settingsTouched = new Set();
      this._models = [];
      this._clearConnectionInputs();
      this._connectionRequested = false;
      this._chatgpt = null;
      this._render();
    }
    if (this._connected) {
      this._loadStatusOnce();
      this._loadConnectionOnce();
    }
  }

  connectedCallback() {
    this._connected = true;
    this._render();
    if (this._hass?.user?.is_admin) this._loadConnectionOnce();
    else this._loadStatusOnce();
  }

  disconnectedCallback() {
    const uncertainAction = this._connectionUncertainAction
      || (this._connectionBusy && ['complete', 'logout', 'settings'].includes(this._connectionActionName) ? this._connectionActionName : null);
    this._connected = false;
    this._invalidateSummaryRequests();
    ++this._connectionToken;
    this._connectionRequested = false;
    this._connectionBusy = false;
    this._connectionActionName = null;
    this._cancelConnectionRequests();
    this._activity = [];
    this._clearConnectionInputs();
    if (uncertainAction) {
      this._connectionUncertain = true;
      this._connectionUncertainAction = uncertainAction;
    }
  }

  getCardSize() {
    return 3;
  }

  _optimizationPath() {
    return this._config.optimizationPath || 'power_sync/optimization';
  }

  _summaryPath() {
    return this._config.summaryPath || 'power_sync/optimization/ai_summary';
  }

  _connectionPath() {
    return 'power_sync/optimization/chatgpt';
  }

  _invalidateSummaryRequests() {
    ++this._requestToken;
    ++this._statusToken;
    this._statusRequested = false;
    this._summary = null;
    this._meta = {};
    this._errorCode = null;
    this._state = this._aiSettings.ai_summary_key_configured ? 'ready' : 'not_configured';
  }

  _summaryTransitioning() {
    return (this._connectionBusy && ['complete', 'logout', 'settings'].includes(this._connectionActionName))
      || (this._connectionUncertain && ['complete', 'logout', 'settings'].includes(this._connectionUncertainAction));
  }

  _clearConnectionInputs() {
    this._callbackUrl = '';
    this._apiKey = '';
    this._login = null;
    this._connectionUncertain = false;
    this._connectionUncertainAction = null;
    for (const id of ['chatgpt-callback', 'openai-key', 'provider-key']) {
      const input = this.shadowRoot?.getElementById(id);
      if (input) input.value = '';
    }
  }

  _applyConnectionStatus(response, hydrateSettings = false) {
    if (!this._disconnectWarningAcknowledged && response.warning === 'Local credentials were removed. Remote disconnection could not be confirmed; disconnect PowerSync in ChatGPT Settings.') this._disconnectWarning = true;
    this._chatgpt = {
      connected: !!response.connected,
      status: response.status || 'disconnected',
      account: response.account || null,
      pending: response.pending || null,
    };
    if (!response.connected) this._models = [];
    this._aiSettings = response.settings || this._aiSettings;
    if (hydrateSettings) this._settingsTouched.clear();
    for (const [field, setting] of [
      ['_apiModel', 'ai_summary_openai_model'],
      ['_localEndpoint', 'ai_summary_local_endpoint'],
      ['_localModel', 'ai_summary_local_model'],
      ['_localTimeout', 'ai_summary_local_timeout'],
      ['_openrouterModel', 'ai_summary_openrouter_model'],
    ]) {
      if (!this._settingsTouched.has(field)) this[field] = this._aiSettings[setting] || '';
    }
    if (!this._providerTouched) this._selectedProvider = this._aiSettings.ai_summary_provider || 'chatgpt';
    if (Array.isArray(response.models)) this._models = response.models;
  }

  _reconcileConnectionStatus(response) {
    const pendingLogin = this._login?.login_id;
    const uncertain = this._connectionUncertain;
    const action = this._connectionUncertainAction;
    const usablePending = !!pendingLogin && response.pending?.login_id === pendingLogin;
    this._applyConnectionStatus(response, uncertain && action === 'settings');
    this._connectionRequested = true;
    this._connectionUncertain = false;
    this._connectionUncertainAction = null;
    this._connectionError = null;
    this._invalidateSummaryRequests();
    this._loadStatusOnce();
    if (uncertain && ['logout', 'settings'].includes(action)) {
      this._clearConnectionInputs();
      if (action === 'settings' && this._aiSettings.ai_summary_key_configured && this._selectedProvider === this._aiSettings.ai_summary_provider) {
        this._connectionTouched = true;
        this._connectionOpen = false;
        this._activity = [];
      }
      return;
    }
    if (!pendingLogin && !uncertain) return;
    if (!usablePending) this._clearConnectionInputs();
    if (response.connected && !usablePending) {
      if (uncertain && action === 'complete') {
        this._disconnectWarning = false;
        this._disconnectWarningAcknowledged = false;
      }
      this._connectionTouched = true;
      this._connectionOpen = false;
      this._activity = [];
    } else if (pendingLogin && !usablePending) {
      this._connectionError = 'login_ended';
    }
  }

  async _loadConnectionOnce() {
    if (this._connectionBusy || this._connectionRequested || !this._hass?.user?.is_admin || typeof this._hass.callApi !== 'function') return;
    this._connectionRequested = true;
    const token = ++this._connectionToken;
    try {
      const response = await this._callConnectionApi('GET');
      if (token !== this._connectionToken) return;
      if (!response?.success) throw new Error('connection_status_failed');
      this._reconcileConnectionStatus(response);
    } catch (_) {
      if (token !== this._connectionToken) return;
      this._connectionError = 'connection_status_failed';
      this._loadStatusOnce();
    }
    this._render();
  }

  _connectionErrorText(code) {
    const messages = {
      connection_status_failed: 'Unable to check the account connection. Try again.',
      login_expired: 'This sign-in expired. Start again with Continue with ChatGPT.',
      login_ended: 'This sign-in has ended. Continue with ChatGPT to start a fresh sign-in.',
      oauth_expired: 'This sign-in expired. Start again with Continue with ChatGPT.',
      invalid_callback: 'Paste the full address beginning http://127.0.0.1:1455/auth/callback, then try again.',
      invalid_callback_url: 'Paste the full address beginning http://127.0.0.1:1455/auth/callback, then try again.',
      invalid_auth_url: 'The OpenAI sign-in link could not be verified. Try starting sign-in again.',
      sign_in_link: 'This is the sign-in link. Finish signing in, then copy the final address beginning http://127.0.0.1:1455/auth/callback.',
      client_timeout: 'Home Assistant is taking too long. Check the connection again before retrying; it may still finish in the background.',
      oauth_state_mismatch: 'This address belongs to a different sign-in. Start again with Continue with ChatGPT.',
      reconnect_required: 'Your ChatGPT connection needs to be renewed. Continue with ChatGPT to reconnect.',
      chatgpt_reconnect_required: 'Your ChatGPT connection needs to be renewed. Continue with ChatGPT to reconnect.',
      provider_auth_failed: 'OpenAI rejected the saved credentials. Reconnect or check your API key.',
      provider_rate_limited: 'OpenAI has reached a usage limit. Check your usage or try again later.',
      invalid_settings: 'Check the model and API key, then try saving again.',
      login_owned: 'Another administrator is signing in to ChatGPT. Wait for them to finish, then try again.',
      login_mismatch: 'This sign-in belongs to a different session. Start again with Continue with ChatGPT.',
      authorization_denied: 'OpenAI sign-in was cancelled. Continue with ChatGPT to try again.',
      registration_incomplete: 'OpenAI sign-in was not completed. Start again with Continue with ChatGPT.',
      account_mismatch: 'Sign in with the ChatGPT account already connected here, or log out before connecting another account.',
      missing_scope: 'OpenAI did not grant the required access. Continue with ChatGPT and approve the requested access.',
      invalid_grant: 'Your ChatGPT connection is no longer valid. Continue with ChatGPT to reconnect.',
      not_connected: 'Continue with ChatGPT to connect your account first.',
      network_error: 'Home Assistant could not reach OpenAI. Try again shortly. If this sign-in ended, continue with ChatGPT to start again.',
      invalid_local_ai_endpoint: 'Enter the local server’s HTTP or HTTPS base address.',
      invalid_local_ai_model: 'Enter the model installed on your local server.',
      invalid_openrouter_model: 'Enter an OpenRouter model identifier, such as anthropic/claude-sonnet-4.',
      provider_unavailable: 'OpenAI is temporarily unavailable. Try again shortly.',
      discovery_failed: 'OpenAI sign-in is temporarily unavailable. Try again shortly.',
      storage_unavailable: 'Home Assistant could not save the connection securely. Try again or check the integration logs.',
      identity_verification_unavailable: 'OpenAI account verification is temporarily unavailable. Try again shortly.',
      invalid_token_response: 'OpenAI returned incomplete sign-in details. Start again with Continue with ChatGPT.',
      invalid_id_token: 'OpenAI account details could not be verified. Start again with Continue with ChatGPT.',
    };
    return messages[code] || 'The account action failed. Try again.';
  }

  _recordActivity(message) {
    // Fixed product messages only: never include keys, URLs or provider payloads.
    if (!this._login && !['start', 'complete'].includes(this._connectionActionName)) return;
    this._activity.push({ time: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' }), message });
    this._activity = this._activity.slice(-24);
  }

  _cancelConnectionRequests() {
    for (const cancel of this._connectionRequests) cancel();
  }

  async _callConnectionApi(method, values) {
    let timer, cancel;
    const timeout = new Promise((_, reject) => {
      cancel = () => { const error = new Error('Request cancelled'); error.code = 'cancelled'; reject(error); };
      timer = setTimeout(() => { const error = new Error('Request timed out'); error.code = 'client_timeout'; reject(error); }, method === 'GET' ? 15000 : this._connectionTimeoutMs);
    });
    this._connectionRequests.add(cancel);
    try {
      return await Promise.race([this._hass.callApi(method, this._connectionPath(), values), timeout]);
    } finally {
      clearTimeout(timer);
      this._connectionRequests.delete(cancel);
    }
  }

  _callbackError(value) {
    try {
      const url = new URL(value);
      if (url.origin === 'https://auth.openai.com') return 'sign_in_link';
      const rawAddress = value.match(/^[^:]+:\/\/([^/?#]*)([^?#]*)/);
      if (url.protocol !== 'http:' || rawAddress?.[1] !== '127.0.0.1:1455' || rawAddress?.[2] !== '/auth/callback' || url.username || url.password || url.hash) return 'invalid_callback';
      if (url.searchParams.getAll('state').length !== 1 || !url.searchParams.get('state')) return 'invalid_callback';
      if (url.searchParams.getAll('code').length === 1 && url.searchParams.get('code')) return null;
      if (url.searchParams.get('error')) return null;
    } catch (_) { /* Keep the entered address in the field for correction. */ }
    return 'invalid_callback';
  }

  async _connectionAction(action, values = {}) {
    if (!this._hass?.user?.is_admin || this._connectionBusy || typeof this._hass.callApi !== 'function') return;
    if (this._connectionUncertain) return;
    if (action === 'complete' && (!this._login?.login_id || !this._callbackUrl.trim())) return;
    if (action === 'complete') {
      const code = this._callbackError(this._callbackUrl.trim());
      if (code) {
        this._connectionError = code;
        this._recordActivity('The redirect address needs correcting before connecting.');
        this._render();
        this.shadowRoot.getElementById('chatgpt-callback')?.focus({ preventScroll: true });
        return;
      }
    }
    const token = ++this._connectionToken;
    if (['complete', 'logout', 'settings'].includes(action)) this._invalidateSummaryRequests();
    this._connectionBusy = true;
    this._connectionActionName = action;
    this._connectionError = null;
    if (action === 'start') this._activity = [];
    this._recordActivity({ start: 'Preparing your OpenAI sign-in…', complete: 'Sending your sign-in result to OpenAI…', cancel: 'Cancelling sign-in…', logout: 'Logging out of ChatGPT…', models: 'Loading the models available to your account…', settings: 'Saving your AI provider settings…' }[action] || 'Updating AI settings…');
    this._render();
    const waitTimer = setTimeout(() => {
      if (token !== this._connectionToken || !this._connectionBusy) return;
      this._recordActivity('Still waiting for Home Assistant to finish. You can leave this page open.');
      this._renderActivity(this.shadowRoot.getElementById('activity-host'));
    }, 10000);
    try {
      const response = await this._callConnectionApi('POST', { action, ...values });
      if (token !== this._connectionToken) return;
      if (!response?.success) {
        const error = new Error('account_action_failed');
        error.code = response?.code;
        error.login_restart_required = response?.login_restart_required;
        throw error;
      }
      if (action === 'start') {
        // Only the OpenAI authorization origin is allowed into this link.
        const invalidAuthUrl = new Error('invalid_auth_url');
        invalidAuthUrl.code = 'invalid_auth_url';
        let authUrl;
        try { authUrl = new URL(response.auth_url); } catch (_) { throw invalidAuthUrl; }
        if (authUrl.origin !== 'https://auth.openai.com' || authUrl.username || authUrl.password || !response.login_id) throw invalidAuthUrl;
        this._callbackUrl = '';
        this._apiKey = '';
        this._showApiKey = false;
        this._selectedProvider = 'chatgpt';
        this._login = { login_id: response.login_id, auth_url: authUrl.href, expires_at: response.expires_at };
      } else if (action === 'cancel') {
        this._clearConnectionInputs();
        if (this._chatgpt) this._chatgpt.pending = null;
      } else if (action === 'models') {
        this._models = Array.isArray(response.models) ? response.models : [];
      } else {
        if (action === 'logout') {
          if (response.warning === 'Local credentials were removed. Remote disconnection could not be confirmed; disconnect PowerSync in ChatGPT Settings.') {
            this._disconnectWarning = true;
            this._disconnectWarningAcknowledged = false;
          }
        }
        this._providerTouched = false;
        this._applyConnectionStatus(response, action === 'settings');
        if (action === 'complete' && response.connected) {
          this._disconnectWarning = false;
          this._disconnectWarningAcknowledged = false;
        }
        this._connectionRequested = true;
        this._clearConnectionInputs();
        if (action === 'complete') this._showApiKey = false;
        this._loadStatusOnce();
        if (action === 'complete' || (action === 'settings' && this._aiSettings.ai_summary_key_configured)) {
          this._connectionTouched = true;
          this._connectionOpen = false;
          this._activity = [];
        }
      }
      this._recordActivity({ start: 'Sign-in is ready. Open OpenAI sign-in in a new tab.', complete: 'ChatGPT connected. You can now generate an explanation.', cancel: 'Sign-in cancelled.', logout: 'ChatGPT disconnected.', models: 'Available models loaded.', settings: 'AI settings saved.' }[action] || 'AI settings updated.');
    } catch (error) {
      if (token !== this._connectionToken) return;
      this._connectionError = error?.body?.code || error?.code || 'account_action_failed';
      this._recordActivity(this._connectionErrorText(this._connectionError));
      const restartRequired = error?.body?.login_restart_required ?? error?.login_restart_required;
      if (['complete', 'cancel'].includes(action) && restartRequired === true) {
        this._clearConnectionInputs();
        if (this._chatgpt) this._chatgpt.pending = null;
      } else if (typeof restartRequired !== 'boolean' && (['complete', 'cancel'].includes(action) || (['start', 'logout', 'settings'].includes(action) && ['client_timeout', 'network_error', 'account_action_failed'].includes(this._connectionError)))) {
        this._connectionUncertain = true;
        this._connectionUncertainAction = action;
        this._recordActivity('Checking whether Home Assistant finished the account action…');
        this._render();
        try {
          const response = await this._callConnectionApi('GET');
          if (token !== this._connectionToken) return;
          if (!response?.success) throw new Error('connection_status_failed');
          this._reconcileConnectionStatus(response);
        } catch (_) {
          if (token !== this._connectionToken) return;
          this._connectionError = 'client_timeout';
        }
      }
    } finally {
      clearTimeout(waitTimer);
      if (token === this._connectionToken) {
        this._connectionBusy = false;
        this._connectionActionName = null;
        if (['complete', 'logout', 'settings'].includes(action)) {
          this._invalidateSummaryRequests();
          this._loadStatusOnce();
        }
        if (!this._login) this._activity = [];
        this._render();
        const focusTarget = action === 'complete' && this._connectionError && this._login ? 'chatgpt-callback' : action === 'start' && this._login ? 'openai-sign-in' : 'connection-toggle';
        this.shadowRoot.getElementById(focusTarget)?.focus({ preventScroll: true });
      }
    }
  }

  _connectionButton(parent, label, handler, secondary = true) {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = label;
    button.className = secondary ? 'secondary' : '';
    button.disabled = this._connectionBusy || this._connectionUncertain;
    button.classList.toggle('busy', this._connectionBusy && !secondary);
    button.addEventListener('click', handler);
    parent.append(button);
    return button;
  }

  _connectionLink(parent, label, href) {
    const link = document.createElement('a');
    link.textContent = label;
    link.href = href;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    parent.append(link);
    return link;
  }

  _renderActivity(parent) {
    if (!parent) return;
    parent.innerHTML = '';
    const active = this._connectionOpen && (this._login || (this._connectionBusy && ['start', 'complete'].includes(this._connectionActionName)));
    if (!active || !this._activity.length) return;
    const title = document.createElement('h4');
    title.textContent = 'Activity';
    const log = document.createElement('div');
    log.className = 'activity-log';
    log.id = 'connection-activity';
    log.setAttribute('role', 'log');
    log.setAttribute('aria-label', 'AI activity');
    log.setAttribute('aria-live', 'polite');
    log.setAttribute('aria-relevant', 'additions');
    log.tabIndex = 0;
    for (const entry of this._activity) {
      const row = document.createElement('p');
      const time = document.createElement('time');
      time.textContent = entry.time;
      const message = document.createElement('span');
      message.textContent = entry.message;
      row.append(time, message);
      log.append(row);
    }
    parent.append(title, log);
    log.scrollTop = log.scrollHeight;
  }

  _renderProviderForm(details, provider, message) {
    const form = document.createElement('form');
    form.className = 'connection-form';
    const current = provider === this._aiSettings.ai_summary_provider;
    const savedKey = current && this._aiSettings.ai_summary_api_key_configured;
    const fields = [];
    if (provider === 'openai') {
      message('OpenAI API usage is billed separately from your ChatGPT plan.');
      fields.push(['openai-model', 'OpenAI model', 'text', this._apiModel || (this._settingsTouched.has('_apiModel') ? '' : 'gpt-6.1-sol'), 'gpt-6.1-sol', value => { this._apiModel = value; this._settingsTouched.add('_apiModel'); }]);
    } else if (provider === 'openrouter') {
      message('Choose any supported OpenRouter model, including Anthropic Claude.');
      fields.push(['openrouter-model', 'OpenRouter model', 'text', this._openrouterModel, 'provider/model', value => { this._openrouterModel = value; this._settingsTouched.add('_openrouterModel'); }]);
    } else if (provider === 'local_openai_compatible') {
      message('Use your Ollama, Open WebUI, or other local OpenAI-compatible server.');
      fields.push(['local-endpoint', 'Local server address', 'text', this._localEndpoint, 'http://192.168.1.10:11434/v1', value => { this._localEndpoint = value; this._settingsTouched.add('_localEndpoint'); }]);
      fields.push(['local-model', 'Installed model', 'text', this._localModel, 'Model name on your server', value => { this._localModel = value; this._settingsTouched.add('_localModel'); }]);
      fields.push(['local-timeout', 'Local AI timeout (seconds)', 'number', this._localTimeout || 120, '120', value => { this._localTimeout = value; this._settingsTouched.add('_localTimeout'); }]);
      message('Wait 30–600 seconds for an explanation. Default: 120 seconds.');
    }
    const keyId = provider === 'openai' ? 'openai-key' : 'provider-key';
    fields.push([keyId, provider === 'local_openai_compatible' ? 'API key (optional)' : 'API key', 'password', this._apiKey, savedKey ? 'Saved key — leave blank to keep it' : 'Enter your provider API key', value => this._apiKey = value]);
    for (const [id, title, type, value, placeholder, update] of fields) {
      const label = document.createElement('label');
      label.htmlFor = id;
      label.textContent = title;
      const input = document.createElement('input');
      input.id = id;
      input.type = type;
      input.value = value;
      if (id === 'local-timeout') { input.min = '30'; input.max = '600'; input.step = '1'; }
      input.placeholder = placeholder;
      input.autocomplete = 'off';
      input.spellcheck = false;
      input.disabled = this._connectionBusy;
      input.required = type !== 'password' || (!savedKey && provider !== 'local_openai_compatible');
      input.addEventListener('input', () => update(input.value));
      form.append(label, input);
    }
    if (savedKey) message('A key is saved for this provider. Leave the field blank to keep it.');
    const controls = document.createElement('div');
    controls.className = 'actions';
    const save = this._connectionButton(controls, this._connectionBusy && this._connectionActionName === 'settings' ? 'Saving AI settings…' : 'Save AI settings', () => {}, false);
    save.type = 'submit';
    if (savedKey) this._connectionButton(controls, 'Remove saved key', () => this._connectionAction('settings', { ai_summary_provider: provider, clear_ai_summary_api_key: true }));
    form.append(controls);
    form.addEventListener('submit', event => {
      event.preventDefault();
      const values = { ai_summary_provider: provider };
      if (provider === 'openai') values.ai_summary_openai_model = this._apiModel.trim() || 'gpt-6.1-sol';
      if (provider === 'openrouter') values.ai_summary_openrouter_model = this._openrouterModel.trim();
      if (provider === 'local_openai_compatible') {
        values.ai_summary_local_endpoint = this._localEndpoint.trim();
        values.ai_summary_local_model = this._localModel.trim();
        values.ai_summary_local_timeout = Number(this._localTimeout || 120);
      }
      if (this._apiKey.trim()) values.ai_summary_api_key = this._apiKey.trim();
      this._connectionAction('settings', values);
    });
    details.append(form);
  }

  _renderConnection(parent) {
    if (!this._hass?.user?.is_admin) return;
    if (this._disconnectWarning) {
      const notice = document.createElement('div');
      notice.className = 'notice';
      notice.id = 'disconnect-notice';
      const message = document.createElement('p');
      message.setAttribute('role', 'alert');
      message.textContent = 'Local credentials were removed. Remote disconnection could not be confirmed; disconnect PowerSync in ChatGPT Settings.';
      const actions = document.createElement('div');
      actions.className = 'actions';
      this._connectionLink(actions, 'Open ChatGPT', 'https://chatgpt.com/');
      this._connectionButton(actions, 'Dismiss disconnection notice', () => {
        this._disconnectWarning = false;
        this._disconnectWarningAcknowledged = true;
        this._render();
        this.shadowRoot.getElementById('connection-toggle')?.focus({ preventScroll: true });
      }).disabled = false;
      notice.append(message, actions);
      parent.append(notice);
    }
    if (!this._connectionTouched) {
      if (this._aiSettings.ai_summary_key_configured) this._connectionOpen = false;
      else if (this._state === 'not_configured') this._connectionOpen = true;
    }
    const panel = document.createElement('section');
    panel.className = 'connection';
    panel.id = 'connection-panel';
    panel.hidden = !this._connectionOpen;
    const disclosure = this._connectionButton(this.shadowRoot.getElementById('header'), '', () => {
      this._connectionTouched = true;
      this._connectionOpen = !this._connectionOpen;
      panel.hidden = !this._connectionOpen;
      details.hidden = !this._connectionOpen;
      disclosure.setAttribute('aria-expanded', String(this._connectionOpen));
      disclosure.setAttribute('aria-label', this._connectionOpen ? 'Close AI settings' : 'AI settings');
      disclosure.title = this._connectionOpen ? 'Close AI settings' : 'AI settings';
      this._renderActivity(activityHost);
    });
    disclosure.disabled = false;
    disclosure.id = 'connection-toggle';
    disclosure.className = 'settings-toggle';
    disclosure.setAttribute('aria-label', this._connectionOpen ? 'Close AI settings' : 'AI settings');
    disclosure.title = this._connectionOpen ? 'Close AI settings' : 'AI settings';
    const icon = document.createElement('ha-icon');
    icon.setAttribute('icon', 'mdi:cog-outline');
    disclosure.append(icon);
    disclosure.setAttribute('aria-expanded', String(this._connectionOpen));
    disclosure.setAttribute('aria-controls', 'connection-details');
    parent.append(panel);
    const details = document.createElement('div');
    details.id = 'connection-details';
    details.hidden = !this._connectionOpen;
    panel.append(details);
    const activityHost = document.createElement('div');
    activityHost.id = 'activity-host';
    const message = (text, className = 'status') => {
      const p = document.createElement('p');
      p.className = className;
      p.textContent = text;
      details.append(p);
    };
    const providers = [
      ['chatgpt', 'ChatGPT (sign in)'], ['openai', 'OpenAI (API key)'],
      ['gemini', 'Gemini'], ['grok', 'Grok'],
      ['openrouter', 'OpenRouter (Claude and other models)'],
      ['local_openai_compatible', 'Ollama / Open WebUI (local)'],
    ];
    const provider = this._selectedProvider || this._aiSettings.ai_summary_provider || 'chatgpt';
    const label = document.createElement('label');
    label.htmlFor = 'ai-provider';
    label.textContent = 'AI provider';
    const select = document.createElement('select');
    select.id = 'ai-provider';
    select.disabled = this._connectionBusy || this._connectionUncertain;
    for (const [id, title] of providers) {
      const option = document.createElement('option');
      option.value = id;
      option.textContent = title;
      option.selected = id === provider;
      select.append(option);
    }
    select.value = provider;
    select.addEventListener('change', () => {
      this._invalidateSummaryRequests();
      ++this._connectionToken;
      this._cancelConnectionRequests();
      this._connectionRequested = false;
      this._selectedProvider = select.value;
      this._providerTouched = true;
      this._apiKey = '';
      this._callbackUrl = '';
      this._connectionError = null;
      this._render();
      this.shadowRoot.getElementById('ai-provider')?.focus({ preventScroll: true });
    });
    details.append(label, select);
    const configured = this._aiSettings.ai_summary_provider;
    if (configured && provider !== configured && this._aiSettings.ai_summary_key_configured) message('Your current provider stays active until you save these settings or finish connecting ChatGPT.');
    if (provider !== 'chatgpt') {
      this._renderProviderForm(details, provider, message);
    } else {
      const connected = this._chatgpt?.connected;
      if (connected) {
        const account = this._chatgpt.account;
        message(`Connected to ChatGPT${account?.email || account?.name ? ` as ${account.email || account.name}` : ''}.`);
        message(configured === 'chatgpt' ? 'Using ChatGPT plan for explanations.' : 'ChatGPT is connected. Select Use ChatGPT plan to use it for explanations.');
        this._connectionLink(details, 'Manage ChatGPT usage', 'https://chatgpt.com/codex/settings/usage');
      } else if (this._chatgpt?.status === 'reconnect_required') {
        message('Reconnect ChatGPT to generate explanations.');
        message('Reset the saved account connection before signing in with a different ChatGPT account.');
      } else {
        message('Sign in to use your ChatGPT plan for explanations.');
      }
      const loginActions = document.createElement('div');
      loginActions.className = 'actions';
      details.append(loginActions);
      if (this._login) {
        this._connectionLink(loginActions, 'Open OpenAI sign-in', this._login.auth_url).id = 'openai-sign-in';
        message('Finish signing in in the new tab. When it redirects to http://127.0.0.1:1455/auth/callback, copy the full final address here, even if that tab cannot connect.');
        const form = document.createElement('form');
        form.className = 'connection-form';
        form.setAttribute('aria-busy', String(this._connectionBusy));
        const label = document.createElement('label');
        label.htmlFor = 'chatgpt-callback';
        label.textContent = 'Final redirect address';
        const input = document.createElement('textarea');
        input.id = 'chatgpt-callback';
        input.rows = 3;
        input.autocomplete = 'off';
        input.spellcheck = false;
        input.placeholder = 'http://127.0.0.1:1455/auth/callback?…';
        input.value = this._callbackUrl;
        input.disabled = this._connectionBusy;
        input.setAttribute('aria-describedby', 'callback-help');
        input.addEventListener('input', () => {
          this._callbackUrl = input.value;
          complete.disabled = this._connectionBusy || this._connectionUncertain || !input.value.trim();
        });
        form.append(label, input);
        const controls = document.createElement('div');
        controls.className = 'actions';
        const complete = this._connectionButton(controls, this._connectionBusy && this._connectionActionName === 'complete' ? this._connectionUncertain ? 'Checking connection…' : 'Connecting to ChatGPT…' : 'Complete connection', () => {}, false);
        complete.type = 'submit';
        complete.disabled = this._connectionBusy || this._connectionUncertain || !this._callbackUrl.trim();
        this._connectionButton(controls, 'Cancel sign-in', () => this._connectionAction('cancel', { login_id: this._login.login_id })).disabled ||= this._connectionUncertain;
        form.append(controls);
        form.addEventListener('submit', event => {
          event.preventDefault();
          this._connectionAction('complete', { login_id: this._login.login_id, callback_url: this._callbackUrl.trim() });
        });
        details.append(form);
        const help = document.createElement('p');
        help.id = 'callback-help';
        help.className = 'status';
        help.textContent = this._connectionUncertain
          ? this._connectionBusy ? 'Home Assistant is checking whether the sign-in finished. Wait for the connection status before trying again.' : 'Check connection again to find out whether the sign-in finished before trying again.'
          : this._connectionBusy ? 'Home Assistant is completing the sign-in with OpenAI. The activity below will show the result.' : 'Paste the final redirect address here, then select Complete connection.';
        details.append(help);
      } else {
        if (this._chatgpt?.pending) message('A previous sign-in is unfinished. Continue with ChatGPT to start a fresh sign-in.');
        this._connectionButton(loginActions, this._connectionBusy && this._connectionActionName === 'start' ? 'Preparing sign-in…' : connected ? 'Reconnect ChatGPT' : 'Continue with ChatGPT', () => this._connectionAction('start'), false).disabled ||= this._connectionUncertain;
        if (this._chatgpt?.pending?.login_id) this._connectionButton(loginActions, 'Cancel unfinished sign-in', () => this._connectionAction('cancel', { login_id: this._chatgpt.pending.login_id })).disabled ||= this._connectionUncertain;
        if (connected) {
          if (configured !== 'chatgpt') this._connectionButton(loginActions, 'Use ChatGPT plan', () => this._connectionAction('settings', { ai_summary_provider: 'chatgpt' }));
          this._connectionButton(loginActions, 'Log out of ChatGPT', () => this._connectionAction('logout'));
          if (!this._models.length) this._connectionButton(loginActions, 'Choose ChatGPT model', () => this._connectionAction('models'));
        } else if (this._chatgpt?.status === 'reconnect_required') {
          this._connectionButton(loginActions, 'Reset ChatGPT account', () => this._connectionAction('logout'));
        }
      }
      if (connected && this._models.length && !this._login) {
        const label = document.createElement('label');
        label.htmlFor = 'chatgpt-model';
        label.textContent = 'ChatGPT model';
        const select = document.createElement('select');
        select.id = 'chatgpt-model';
        select.disabled = this._connectionBusy || this._connectionUncertain;
        const placeholder = document.createElement('option');
        placeholder.value = '';
        placeholder.textContent = 'Choose a model';
        select.append(placeholder);
        for (const model of this._models) {
          if (typeof model?.id !== 'string') continue;
          const option = document.createElement('option');
          option.value = model.id;
          option.textContent = model.name || model.id;
          option.selected = model.id === this._aiSettings.ai_summary_openai_model;
          select.append(option);
        }
        select.addEventListener('change', () => {
          if (select.value) this._connectionAction('settings', { ai_summary_provider: 'chatgpt', ai_summary_openai_model: select.value });
        });
        details.append(label, select);
      }
    }
    if (this._connectionError) {
      const error = document.createElement('p');
      error.className = 'notice';
      error.setAttribute('role', 'alert');
      error.textContent = this._connectionErrorText(this._connectionError);
      details.append(error);
    }
    if (['connection_status_failed', 'client_timeout'].includes(this._connectionError)) {
      this._connectionButton(details, 'Check connection again', () => {
        this._connectionRequested = false;
        this._loadConnectionOnce();
      }).disabled = this._connectionBusy;
    }
    details.append(activityHost);
    this._renderActivity(activityHost);
  }

  async _loadStatusOnce() {
    if (this._summaryTransitioning() || this._statusRequested || !this._hass || typeof this._hass.callApi !== 'function') return;
    this._statusRequested = true;
    const token = ++this._statusToken;
    this._state = 'checking_status';
    this._render();
    try {
      const response = await this._hass.callApi('GET', this._optimizationPath());
      if (token !== this._statusToken) return;
      const status = response?.ai_summary;
      this._summaryTimeoutSeconds = status?.client_timeout_seconds;
      if (response?.features?.ai_summary === false || !status) {
        this._state = 'unavailable';
      } else if (!status.configured || status.state === 'not_configured') {
        this._state = 'not_configured';
      } else if (status.summary && (status.state === 'ready' || status.state === 'stale')) {
        this._summary = status.summary;
        this._meta = {
          cacheHit: true,
          stale: status.state === 'stale',
          refreshError: status.last_error?.code || null,
        };
        this._state = 'content';
        this._expanded = false;
      } else if (status.last_error) {
        this._errorCode = status.last_error.code || 'request_failed';
        this._state = 'error';
      } else if (status.state === 'optimizer_unavailable' || status.state === 'plan_stale') {
        this._errorCode = status.last_error?.code || status.state;
        this._state = 'unavailable';
      } else {
        this._state = 'ready';
      }
    } catch (_) {
      if (token !== this._statusToken) return;
      this._state = 'unavailable';
    }
    this._render();
  }

  _retryStatus() {
    this._statusRequested = false;
    this._loadStatusOnce();
  }

  _toggleExpanded() {
    if (this._state !== 'content' || !this._summary) return;
    this._expanded = !this._expanded;
    this._render();
  }

  async _generate(refresh) {
    if (!this._hass || typeof this._hass.callApi !== 'function' || this._state === 'loading' || this._summaryTransitioning()) return;
    const requestToken = ++this._requestToken;
    this._expanded = true;
    this._state = 'loading';
    this._errorCode = null;
    this._render();
    try {
      let timeoutId;
      const timeout = new Promise((_, reject) => {
        timeoutId = setTimeout(() => {
          const error = new Error('AI summary response timed out');
          error.code = 'client_timeout';
          reject(error);
        }, Math.min(605000, Math.max(35000, Number(this._aiSettings.ai_summary_client_timeout_seconds || this._summaryTimeoutSeconds) * 1000 || AI_SUMMARY_CLIENT_TIMEOUT_MS)));
      });
      let response;
      try {
        response = await Promise.race([
          this._hass.callApi('POST', this._summaryPath(), { refresh: !!refresh }),
          timeout,
        ]);
      } finally {
        clearTimeout(timeoutId);
      }
      if (requestToken !== this._requestToken) return;
      if (!response?.success || !response.summary || typeof response.summary !== 'object') {
        const invalidResponse = new Error('Invalid AI summary response');
        invalidResponse.code = response?.code || 'invalid_provider_response';
        throw invalidResponse;
      }
      this._summary = response.summary;
      this._meta = {
        cacheHit: !!response.cache_hit,
        stale: !!response.stale,
      };
      this._state = 'content';
    } catch (err) {
      if (requestToken !== this._requestToken) return;
      this._errorCode = err?.body?.code || err?.code || 'request_failed';
      if (this._summary) {
        this._meta = { ...this._meta, refreshError: this._errorCode };
        this._state = 'content';
      } else {
        this._state = this._errorCode === 'ai_not_configured' ? 'not_configured' : 'error';
      }
    }
    this._render();
  }

  _errorText(code) {
    const messages = {
      ai_not_configured: 'Choose and connect an AI provider in AI settings below.',
      optimizer_unavailable: 'Smart Optimization is unavailable, so there is no plan to explain.',
      plan_stale: 'The optimizer plan is not ready yet. Try again after the next optimization cycle.',
      plan_changed: 'The plan changed while the explanation was generated. Try again.',
      provider_auth_failed: 'The selected provider rejected the saved credentials. Check your AI account settings.',
      chatgpt_reconnect_required: 'Reconnect ChatGPT in AI settings to generate explanations.',
      chatgpt_not_enabled: 'Enable ChatGPT plan sharing in your ChatGPT settings, then try again.',
      chatgpt_usage_limit: 'Your ChatGPT plan has reached a usage limit. Check usage in AI settings or try again later.',
      reconnect_required: 'Reconnect ChatGPT in AI settings to generate explanations.',
      provider_rate_limited: 'The selected provider rate-limited this request. Try again later.',
      provider_timeout: 'The selected provider timed out. Try again later.',
      client_timeout: 'PowerSync did not receive the explanation response in time. Try again.',
      provider_unavailable: 'The selected provider is currently unavailable.',
      storage_unavailable: 'Home Assistant could not access or save the ChatGPT connection securely. Check the integration logs and try again.',
      invalid_provider_response: 'The provider returned an explanation PowerSync could not safely display.',
      request_failed: 'The explanation request failed. Try again.',
    };
    return messages[code] || messages.request_failed;
  }

  _appendTextBlock(parent, title, value) {
    if (typeof value !== 'string' || !value.trim()) return;
    const block = document.createElement('p');
    block.className = 'summary-row';
    const heading = document.createElement('strong');
    heading.textContent = `${title}: `;
    const text = document.createElement('span');
    text.textContent = value;
    block.append(heading, text);
    parent.append(block);
  }

  _appendList(parent, title, values, mapper) {
    const items = Array.isArray(values) ? values.map(mapper).filter(Boolean) : [];
    if (!items.length) return;
    const block = document.createElement('section');
    const heading = document.createElement('h4');
    heading.textContent = title;
    const list = document.createElement('ul');
    for (const value of items) {
      const item = document.createElement('li');
      item.textContent = value;
      list.append(item);
    }
    block.append(heading, list);
    parent.append(block);
  }

  _timelineText(item) {
    if (!item || typeof item.reason !== 'string') return null;
    const formatTime = (value) => {
      const parsed = new Date(value);
      return Number.isNaN(parsed.getTime())
        ? ''
        : parsed.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', timeZone: this._hass?.config?.time_zone });
    };
    const start = formatTime(item.start);
    const end = formatTime(item.end);
    const time = start ? (end && end !== start ? `${start} - ${end}` : start) : '';
    const action = typeof item.action === 'string'
      ? item.action.replace(/_/g, ' ').replace(/\b\w/g, (char) => char.toUpperCase())
      : '';
    return [time, action, item.reason.trim()].filter(Boolean).join(' — ');
  }

  _forecastWindowStats(window) {
    // Older summaries contain raw readings; longer windows already carry
    // deterministic aggregates. Show both shapes without dropping evidence.
    const stats = (key) => {
      const supplied = window?.summary?.[key];
      if (supplied && [supplied.min, supplied.average, supplied.max].every(value => typeof value === 'number' && Number.isFinite(value))) return supplied;
      const values = (Array.isArray(window?.values) ? window.values : [])
        .map(slot => slot?.[key]).filter(value => typeof value === 'number' && Number.isFinite(value));
      if (!values.length) return null;
      return { min: Math.min(...values), average: values.reduce((sum, value) => sum + value, 0) / values.length, max: Math.max(...values) };
    };
    const solar = stats('solar_kw');
    const load = stats('load_kw');
    if (!solar || !load) return null;
    return { solar, load };
  }

  _forecastSummaryText(window) {
    const stats = this._forecastWindowStats(window);
    if (!stats) return null;
    const average = value => Number(value.average.toFixed(1));
    return `Solar ${average(stats.solar)} kW · Home ${average(stats.load)} kW`;
  }

  _appendForecastEvidence(parent, evidence) {
    if (!evidence || typeof evidence !== 'object') return;
    const block = document.createElement('section');
    if (evidence.status === 'unavailable') {
      const notice = document.createElement('p');
      notice.className = 'notice';
      notice.textContent = 'Forecast evidence is unavailable for this plan snapshot.';
      block.append(notice);
      parent.append(block);
      return;
    }
    if (evidence.status === 'changed' || evidence.changed_since_last_explained) {
      const notice = document.createElement('p');
      notice.className = 'notice';
      notice.textContent = 'Forecast data changed since the last explanation. These values belong to the displayed plan snapshot.';
      block.append(notice);
    }
    const windows = document.createElement('details');
    windows.className = 'forecast-windows';
    windows.open = !!this._forecastWindowsExpanded;
    windows.addEventListener('toggle', () => { this._forecastWindowsExpanded = windows.open; });
    const heading = document.createElement('summary');
    windows.append(heading);
    let rows = 0;
    for (const window of Array.isArray(evidence.windows) ? evidence.windows : []) {
      const values = Array.isArray(window?.values) ? window.values : [];
      const overview = this._forecastSummaryText(window);
      if (!overview) continue;
      const label = this._timelineText({ start: window.start, end: window.end, action: window.action || '', reason: '' })
        .split(' — ').filter(Boolean).slice(0, 2).join(' — ');
      const row = document.createElement('details');
      row.className = 'forecast-window';
      const rowHeading = document.createElement('summary');
      rowHeading.textContent = [label, overview].filter(Boolean).join(' — ');
      row.append(rowHeading);
      const stats = this._forecastWindowStats(window);
      const range = value => `${value.min.toFixed(1)}–${value.max.toFixed(1)} kW`;
      const ranges = document.createElement('p');
      ranges.textContent = `Forecast ranges: solar ${range(stats.solar)}; home use ${range(stats.load)}.`;
      row.append(ranges);
      windows.append(row);
      rows++;
      if (!values.length) continue;
      const raw = document.createElement('details');
      const rawHeading = document.createElement('summary');
      rawHeading.textContent = 'Five-minute readings';
      raw.append(rawHeading);
      const slots = values.map((slot) => {
        const time = new Date(slot?.timestamp);
        const renderedTime = Number.isNaN(time.getTime()) ? '' : time.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', timeZone: this._hass?.config?.time_zone });
        const solar = slot?.solar_kw;
        const load = slot?.load_kw;
        if (typeof solar !== 'number' || typeof load !== 'number' || !Number.isFinite(solar) || !Number.isFinite(load)) return null;
        return `${renderedTime ? `${renderedTime}: ` : ''}solar ${solar.toFixed(2)} kW, load ${load.toFixed(2)} kW`;
      }).filter(Boolean);
      const list = document.createElement('ul');
      for (const slot of slots) {
        const item = document.createElement('li');
        item.textContent = slot;
        list.append(item);
      }
      raw.append(list);
      row.append(raw);
    }
    if (rows) {
      heading.textContent = `Forecast windows (${rows}) · averages`;
      block.append(windows);
    } else {
      const notice = document.createElement('p');
      notice.className = 'notice';
      notice.textContent = 'Forecast evidence is unavailable for this plan snapshot.';
      block.append(notice);
    }
    parent.append(block);
  }

  _renderContent(body) {
    const summary = this._summary || {};
    const badges = document.createElement('div');
    badges.className = 'badges';
    const provider = typeof summary.provider === 'string' ? summary.provider : '';
    for (const label of [
      summary.summary_source === 'plan' ? 'Plan summary' : provider ? provider.toUpperCase() : null,
      this._meta.cacheHit ? 'Cached' : null,
      this._meta.stale ? 'Older plan' : null,
    ].filter(Boolean)) {
      const badge = document.createElement('span');
      badge.textContent = label;
      badges.append(badge);
    }
    if (badges.childElementCount) body.append(badges);
    if (this._meta.stale) {
      const stale = document.createElement('p');
      stale.className = 'notice';
      stale.textContent = 'This explanation describes an older plan. Refresh it to explain the current plan.';
      body.append(stale);
    }
    if (this._meta.refreshError) {
      const refreshError = document.createElement('p');
      refreshError.className = 'notice';
      refreshError.textContent = `${this._errorText(this._meta.refreshError)} Showing the previous explanation.`;
      body.append(refreshError);
    }
    const hasDecisionContract = ['now', 'next', 'why_it_matters', 'expected_outcome']
      .some((key) => typeof summary[key] === 'string' && summary[key].trim());
    if (typeof summary.headline === 'string' && summary.headline.trim()) {
      const headline = document.createElement('p');
      headline.className = 'headline';
      headline.textContent = summary.headline;
      body.append(headline);
    }
    const dayAhead = summary.day_ahead && typeof summary.day_ahead.text === 'string'
      ? summary.day_ahead.text.trim()
      : '';
    if (dayAhead) {
      // Grounded server story: every number and time is from the plan facts.
      const story = document.createElement('section');
      story.className = 'day-ahead';
      const storyHeading = document.createElement('h4');
      storyHeading.textContent = 'The day ahead';
      const storyText = document.createElement('p');
      storyText.textContent = dayAhead;
      story.append(storyHeading, storyText);
      body.append(story);
    }
    if (hasDecisionContract) {
      this._appendTextBlock(body, 'Right now', summary.now);
      this._appendTextBlock(body, 'Next', summary.next);
      this._appendTextBlock(body, 'Why this plan', summary.why_it_matters);
      this._appendTextBlock(body, 'Expected outcome', summary.expected_outcome);
    } else {
      this._appendTextBlock(body, 'Overview', summary.overview);
      this._appendTextBlock(body, 'Strategy', summary.strategy);
    }
    const timeline = Array.isArray(summary.important_actions)
      ? summary.important_actions
      : summary.action_explanations;
    const details = document.createElement('details');
    details.className = 'explanation-details';
    details.open = !!this._detailsExpanded;
    details.addEventListener('toggle', () => { this._detailsExpanded = details.open; });
    const detailsHeading = document.createElement('summary');
    detailsHeading.textContent = 'Details';
    details.append(detailsHeading);
    this._appendList(details, 'Optional timeline', timeline, (item) => this._timelineText(item));
    this._appendForecastEvidence(details, summary.forecast_evidence);
    this._appendList(body, 'What may change', summary.caveats, (item) => typeof item === 'string' ? item : null);
    if (details.childElementCount > 1) body.append(details);
    if (typeof summary.generated_at === 'string') {
      const generated = document.createElement('p');
      generated.className = 'generated';
      const parsed = new Date(summary.generated_at);
      generated.textContent = Number.isNaN(parsed.getTime())
        ? 'Explanation generated previously'
        : `Generated ${parsed.toLocaleString()}`;
      body.append(generated);
    }
  }

  _render() {
    if (!this.shadowRoot) return;
    this.shadowRoot.innerHTML = `
      <style>
        ha-card { padding: 18px; }
        .header { display:flex; align-items:center; gap:10px; }
        .header.open { margin-bottom:12px; }
        .header ha-icon { color:var(--cyan-color, #00bcd4); }
        .toggle { margin-left:auto; width:36px; height:36px; padding:0; border-radius:50%; display:flex; align-items:center; justify-content:center; background:transparent; color:var(--primary-text-color); }
        .settings-toggle { margin-inline-start:auto; flex:none; width:36px; height:36px; padding:0; display:flex; align-items:center; justify-content:center; background:transparent; color:var(--secondary-text-color); }
        .settings-toggle:hover { background:var(--secondary-background-color); color:var(--primary-text-color); }
        .header:has(.settings-toggle) .toggle { margin-left:0; }
        .header .settings-toggle ha-icon { color:inherit; }
        .toggle:hover { background:var(--secondary-background-color); }
        .toggle ha-icon { color:inherit; }
        h3 { margin:0; font-size:18px; }
        h4 { margin:14px 0 5px; font-size:14px; }
        p { margin:0; line-height:1.45; }
        ul { margin:6px 0 0; padding-left:20px; }
        li { margin:5px 0; line-height:1.4; }
        .badges { display:flex; gap:7px; flex-wrap:wrap; margin-bottom:10px; }
        .badges span { padding:3px 8px; border-radius:999px; background:rgba(var(--rgb-cyan-color, 0,188,212),0.13); font-size:11px; font-weight:700; }
        .notice { padding:9px 10px; border-radius:9px; background:rgba(var(--rgb-orange-color,255,152,0),0.13); }
        .headline { font-size:16px; font-weight:700; line-height:1.4; }
        .summary-row { margin:8px 0; line-height:1.5; }
        .explanation-details { margin-top:12px; }
        .day-ahead { margin:8px 0 12px; padding:10px 12px; border-radius:10px; background:rgba(var(--rgb-primary-color, 3, 169, 244), 0.08); }
        .day-ahead h4 { margin:0 0 4px; }
        .day-ahead p { margin:0; line-height:1.45; }
        .forecast-window { margin-inline-start:10px; }
        .forecast-window > summary { font-weight:400; font-size:13px; }
        summary { cursor:pointer; padding:6px 0; font-weight:600; }
        .status { color:var(--secondary-text-color); }
        .generated { margin-top:13px; color:var(--secondary-text-color); font-size:12px; }
        .actions { display:flex; gap:9px; flex-wrap:wrap; margin-top:14px; }
        button { border:0; border-radius:9px; padding:9px 13px; cursor:pointer; background:var(--primary-color); color:var(--text-primary-color, white); font-weight:600; }
        button.secondary { background:var(--secondary-background-color); color:var(--primary-text-color); }
        button:disabled { opacity:.55; cursor:default; }
        button.busy:disabled { opacity:1; cursor:progress; }
        button, a, input, textarea, select { font:inherit; }
        button, a { min-height:40px; overflow-wrap:anywhere; }
        button:focus-visible, a:focus-visible, input:focus-visible, textarea:focus-visible, select:focus-visible { outline:2px solid var(--primary-color); outline-offset:3px; }
        a { color:var(--primary-color); text-underline-offset:3px; display:inline-flex; align-items:center; }
        .connection { margin-top:14px; padding-top:12px; border-top:1px solid var(--divider-color); }
        .connection p, .connection form, .connection > div > button { margin-top:12px; }
        .connection p { overflow-wrap:anywhere; }
        .connection-form { display:grid; gap:8px; }
        .connection label { display:block; margin-top:12px; font-size:14px; }
        .activity-log { max-height:140px; overflow-y:auto; scrollbar-width:thin; scrollbar-color:var(--divider-color) transparent; border-top:1px solid var(--divider-color); padding-top:4px; }
        .activity-log p { display:flex; gap:10px; margin:6px 0; font-size:14px; }
        .activity-log time { color:var(--secondary-text-color); font-variant-numeric:tabular-nums; flex:none; }
        .activity-log span { min-width:0; overflow-wrap:anywhere; }
        .activity-log:focus-visible { outline:2px solid var(--primary-color); outline-offset:3px; }
        input, textarea, select { box-sizing:border-box; display:block; width:100%; min-width:0; padding:10px; border:1px solid var(--divider-color); border-radius:6px; color:var(--primary-text-color); background:var(--card-background-color); caret-color:var(--primary-color); }
        textarea { resize:vertical; }
        input::placeholder, textarea::placeholder { color:var(--secondary-text-color); opacity:1; }
        @media (max-width:400px) { ha-card { padding:14px; } .header h3 { font-size:16px; } .actions button { flex:1 1 auto; } }
        [hidden] { display:none !important; }
        .boundary { margin-top:12px; color:var(--secondary-text-color); font-size:12px; }
      </style>
      <ha-card>
        <div class="header" id="header"><ha-icon icon="mdi:creation-outline"></ha-icon><h3>AI Plan Explanation</h3><button class="toggle" id="toggle" type="button" hidden></button></div>
        <div id="body" aria-live="polite"></div>
        <div class="actions" id="actions"></div>
        <div id="connection" aria-live="polite"></div>
        <p class="boundary" id="boundary">Descriptive only. AI cannot change or execute the optimizer plan.</p>
      </ha-card>`;
    const header = this.shadowRoot.getElementById('header');
    const body = this.shadowRoot.getElementById('body');
    const actions = this.shadowRoot.getElementById('actions');
    const boundary = this.shadowRoot.getElementById('boundary');
    const toggle = this.shadowRoot.getElementById('toggle');
    const hasContent = this._state === 'content' && !!this._summary;
    if (hasContent) {
      toggle.hidden = false;
      toggle.setAttribute('aria-expanded', String(this._expanded));
      toggle.setAttribute('aria-label', this._expanded ? 'Minimize AI explanation' : 'Expand AI explanation');
      toggle.title = this._expanded ? 'Minimize explanation' : 'Expand explanation';
      const toggleIcon = document.createElement('ha-icon');
      toggleIcon.setAttribute('icon', this._expanded ? 'mdi:chevron-up' : 'mdi:chevron-down');
      toggle.append(toggleIcon);
      toggle.addEventListener('click', () => this._toggleExpanded());
    }
    const showDetails = !hasContent || this._expanded;
    header.classList.toggle('open', showDetails);
    body.hidden = !showDetails;
    actions.hidden = !showDetails;
    boundary.hidden = !showDetails;
    if (hasContent && this._expanded) {
      this._renderContent(body);
    } else if (!hasContent) {
      const status = document.createElement('p');
      status.className = 'status';
      const textByState = {
        initial: 'Checking AI explanation availability…',
        checking_status: 'Checking AI explanation availability…',
        ready: 'Generate a plain-language explanation of the current deterministic plan.',
        not_configured: this._hass?.user?.is_admin ? 'Choose an AI provider in AI settings below to generate explanations.' : 'Ask a Home Assistant administrator to connect an AI provider for explanations.',
        loading: 'Generating the explanation…',
        unavailable: this._errorText(this._errorCode || 'optimizer_unavailable'),
        error: this._errorText(this._errorCode),
      };
      status.textContent = textByState[this._state] || textByState.error;
      body.append(status);
    }
    if (this._state === 'ready' || this._state === 'error' || this._state === 'loading') {
      const generate = document.createElement('button');
      generate.textContent = this._state === 'loading' ? 'Generating…' : 'Generate explanation';
      generate.disabled = this._state === 'loading' || this._summaryTransitioning();
      generate.addEventListener('click', () => this._generate(false));
      actions.append(generate);
    }
    if (hasContent && this._expanded) {
      const refresh = document.createElement('button');
      refresh.className = 'secondary';
      refresh.textContent = 'Refresh explanation';
      refresh.addEventListener('click', () => this._generate(true));
      actions.append(refresh);
    }
    if (this._state === 'not_configured' || this._state === 'unavailable') {
      const checkAgain = document.createElement('button');
      checkAgain.className = 'secondary';
      checkAgain.textContent = 'Check settings again';
      checkAgain.addEventListener('click', () => this._retryStatus());
      actions.append(checkAgain);
    }
    this._renderConnection(this.shadowRoot.getElementById('connection'));
  }
}

if (!customElements.get('power-sync-ai-plan-explanation')) {
  customElements.define('power-sync-ai-plan-explanation', PowerSyncAIPlanExplanation);
}

const EV_PANEL_FETCH_INTERVAL_MS = 30000;
const EV_PANEL_CACHE = window.__powerSyncEVPanelCache || new Map();
window.__powerSyncEVPanelCache = EV_PANEL_CACHE;

const EV_PANEL_PATHS = {
  status: 'power_sync/ev/loadpoints/status',
  solar: 'power_sync/ev/solar_surplus_config',
  price: 'power_sync/ev/price_level_charging/settings',
  scheduled: 'power_sync/ev/scheduled_charging/settings',
  autoStatus: 'power_sync/ev/auto_schedule/status',
  autoSettings: 'power_sync/ev/auto_schedule/settings',
  autoSuggestions: 'power_sync/ev/auto_schedule/suggestions',
  autoToggle: 'power_sync/ev/auto_schedule/toggle',
  sharedCharger: 'power_sync/ev/shared_charger',
  homePower: 'power_sync/ev/home_power/settings',
  vehicleConfig: 'power_sync/ev/vehicle_config',
  vehicles: 'power_sync/ev/vehicles',
  boost: 'power_sync/ev/boost',
  optimization: 'power_sync/optimization',
};

const EV_RETURN_SUMMARY = {
  owner_not_home: 'You said it is not home tonight. No home charging is planned.',
  owner_home_at: 'Planned from the time you gave.',
  owner_home_tonight: 'You said it is home tonight. Charging is planned from this evening.',
  owner_home_at_overdue: 'Your arrival time passed, so no home charging is planned until it arrives.',
  navigation: 'Navigating home. Charging is planned from its arrival time.',
  range_shortfall: 'Not enough range to get home, so it will charge on the way.',
  learned: 'Planned from its usual return time.',
  nearby: 'Close to home, so charging is planned from this evening.',
  no_return_evidence: 'No sign it is coming home, so no home charging is planned until it arrives.',
};

function evReturnThreshold(value) {
  const n = Number(value);
  if (value === undefined || value === null || value === '' || !Number.isFinite(n)) return 1;
  return Math.round(Math.min(10, Math.max(0, n)) * 2) / 2;
}

function evReturnThresholdLabel(value) {
  return value <= 0 ? 'Never ask' : `$${value.toFixed(2)}`;
}

const EV_MANUAL_SOURCE_HELP = {
  solar_only: 'Solar Only: charges from spare solar. It pauses when solar drops instead of using the grid.',
  limited_grid_solar: 'Limited Grid + Solar: adds grid power up to the site import limit, leaving room for the home battery to keep charging.',
  full_grid_solar: 'Full Grid + Solar: charges now at the charger rate, using the grid as needed.',
};

// Weekday keys follow the HA contract: "0" is Monday through "6" Sunday.
const EV_WEEKDAYS = [['0', 'Mon', 'Monday'], ['1', 'Tue', 'Tuesday'], ['2', 'Wed', 'Wednesday'],
  ['3', 'Thu', 'Thursday'], ['4', 'Fri', 'Friday'], ['5', 'Sat', 'Saturday'], ['6', 'Sun', 'Sunday']];

// Smart Schedule "Charge from" choices (HA charge_from) with their help text.
const EV_CHARGE_FROM = [
  ['cheapest', 'Any source', 'Spare solar first, then grid at or below your price limit. Your home battery may also be used.'],
  ['solar_battery', 'Solar + home battery', 'Never uses the grid. Uses spare solar, then the home battery down to your floor.'],
  ['solar_only', 'Solar only', 'Spare solar only. Never uses the grid or the home battery.'],
];

// Canonical Smart Schedule settings the editor writes, labelled for save
// confirmations. The on/off toggle has its own endpoint.
const EV_SMART_FIELDS = {
  charge_from: 'Charge from',
  home_battery_floor: 'Keep home battery above',
  grid_after_floor: 'Use grid after the floor',
  target_soc: 'Target',
  departure_times: 'Departure times',
  max_grid_price_cents: 'Maximum grid price',
  must_reach_by_departure: 'Must reach target by departure',
  auto_apply_suggestions: 'Learn from my trips',
};

// Grid may be used by Any source ('cheapest'), or by Solar + home battery after the floor.
function evSmartUsesGrid(chargeFrom, gridAfterFloor) {
  return chargeFrom === 'cheapest' || (chargeFrom === 'solar_battery' && gridAfterFloor === true);
}

// Per-car settings, the same ones as the mobile app's Per-Vehicle Settings. A
// value the car's profile lacks comes from its Smart Schedule, then the default.
const EV_CAR_FIELDS = {
  solar_charging_enabled: { label: 'Solar Charging', saved: config => config?.solar_charging_enabled !== false },
  priority: { label: 'Priority', saved: config => Number(config?.priority ?? 1) },
  min_amps: { label: 'Minimum charge rate', unit: 'A', min: 1, max: 100, alias: 'min_charge_amps',
    saved: (config, smart) => Number(config?.min_amps ?? config?.min_charge_amps ?? smart?.min_charge_amps ?? 5) },
  max_amps: { label: 'Maximum charge rate', unit: 'A', min: 1, max: 100, alias: 'max_charge_amps',
    saved: (config, smart) => Number(config?.max_amps ?? config?.max_charge_amps ?? smart?.max_charge_amps ?? 32) },
  phases: { label: 'Phases', saved: (config, smart) => Number(config?.phases ?? smart?.phases ?? 1) },
  voltage: { label: 'Voltage', unit: 'V', min: 100, max: 500, saved: (config, smart) => Number(config?.voltage ?? smart?.voltage ?? 240) },
};

// Charger details a first save must keep: a new profile replaces the ones in
// the car's Smart Schedule.
const EV_CAR_CARRIED = ['charger_type', 'charger_switch_entity', 'charger_amps_entity', 'charger_status_entity',
  'charger_power_entity', 'ocpp_charger_id', 'pre_charge_wake_entity', 'pre_charge_wake_duration_seconds'];

// "Tesla BLE (comet_ble)" is a generated name; show the car part, "Comet".
// Any other name, and a prefix with no car part ("tesla_ble"), stays as it is.
function evCarName(name) {
  const prefix = /^Tesla BLE \((.+)\)$/i.exec(String(name ?? '').trim())?.[1];
  const words = (prefix || '').split(/[_\s-]+/).filter(word => word && !/^(ble|tesla)$/i.test(word));
  if (!words.length) return name;
  return words.map(word => word.charAt(0).toUpperCase() + word.slice(1)).join(' ');
}

function evCarValues(config, smart) {
  return Object.fromEntries(Object.entries(EV_CAR_FIELDS).map(([key, field]) => [key, field.saved(config, smart)]));
}

// Bounds match MIN/MAX_SHARED_CIRCUIT_LIMIT_AMPS in automations/ev_phase_allocator.py.
const SHARED_CIRCUIT_MIN_AMPS = 6;
const SHARED_CIRCUIT_MAX_AMPS = 400;

function _sharedCircuitFrom(result) {
  const body = result?.status === 'fulfilled' ? result.value : null;
  const settings = body?.success === false ? null : body?.settings;
  if (!settings || body.shared_circuit_supported !== true) return null;
  const limit = Number(settings.shared_circuit_limit_amps);
  return { enabled: settings.shared_circuit_enabled === true, limit: Number.isFinite(limit) ? limit : 32 };
}

class PowerSyncEVPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: 'open' });
    this._config = {};
    this._hass = null;
    this._data = null;
    this._error = null;
    this._notice = null;
    this._loading = false;
    this._savingKey = null;
    this._lastFetch = 0;
    this._lastRequestStartedAt = 0;
    this._renderQueued = false;
    this._lastRenderSignature = '';
    this._resizeObserver = null;
    this._pollTimer = null;
    this._delayTimerTick = null;
    this._selectedLoadpointId = null;
    this._durationMinutes = 60;
    this._policy = 'solar_only';
    this._preserveHomeBattery = false;
    this._modesExpanded = false;
    this._openCars = new Set();
    this._settingDrafts = new Map();
    this._loadGeneration = 0;
  }

  setConfig(config) {
    this._config = config || {};
    this._lastRenderSignature = '';
    this._restoreCachedData();
    this._scheduleRender();
    this._maybeLoadData(true);
  }

  set hass(hass) {
    this._hass = hass;
    this._maybeLoadData(false);
    this._scheduleRenderIfChanged();
  }

  connectedCallback() {
    if (!this._resizeObserver && 'ResizeObserver' in window) {
      this._resizeObserver = new ResizeObserver(() => this._scheduleRenderIfChanged());
      this._resizeObserver.observe(this);
    }
    this._maybeLoadData(true);
    this._schedulePoll();
    this._scheduleRender();
  }

  disconnectedCallback() {
    if (this._resizeObserver) {
      this._resizeObserver.disconnect();
      this._resizeObserver = null;
    }
    if (this._pollTimer) {
      window.clearTimeout(this._pollTimer);
      this._pollTimer = null;
    }
    if (this._delayTimerTick) {
      window.clearInterval(this._delayTimerTick);
      this._delayTimerTick = null;
    }
  }

  _schedulePoll() {
    if (this._pollTimer !== null) return;
    const remaining = this._lastRequestStartedAt + EV_PANEL_FETCH_INTERVAL_MS - Date.now();
    const delay = remaining > 0 ? remaining : EV_PANEL_FETCH_INTERVAL_MS;
    this._pollTimer = window.setTimeout(() => {
      this._pollTimer = null;
      this._maybeLoadData(false);
      this._schedulePoll();
    }, delay);
  }

  getCardSize() {
    return 8;
  }

  _cacheKey() {
    return this._config?.cacheKey || 'power-sync-ev-panel';
  }

  _restoreCachedData() {
    const cached = EV_PANEL_CACHE.get(this._cacheKey());
    if (!cached?.data) return false;
    const fetchedAt = cached.fetchedAt || 0;
    const startedAt = cached.startedAt ?? fetchedAt;
    if (Date.now() - startedAt >= EV_PANEL_FETCH_INTERVAL_MS) return false;
    this._data = cached.data;
    this._error = null;
    this._lastFetch = fetchedAt;
    this._lastRequestStartedAt = startedAt;
    this._syncSelectedLoadpoint();
    return true;
  }

  _maybeLoadData(force) {
    if (!this._hass || typeof this._hass.callApi !== 'function') return;
    const now = Date.now();
    if (this._loading || this._savingKey) return;
    if (!force && this._data && now - this._lastRequestStartedAt < EV_PANEL_FETCH_INTERVAL_MS) return;
    if (!force && this._restoreCachedData()) {
      this._scheduleRender();
      return;
    }

    const cacheKey = this._cacheKey();
    const cached = EV_PANEL_CACHE.get(cacheKey);
    if (!force && cached?.promise) {
      this._adoptLoadPromise(cacheKey, cached.promise);
      return;
    }

    this._loadData(cacheKey);
  }

  _adoptLoadPromise(cacheKey, promise) {
    const generation = ++this._loadGeneration;
    this._loading = true;
    promise
      .then((data) => {
        if (cacheKey !== this._cacheKey() || generation !== this._loadGeneration) return;
        const cached = EV_PANEL_CACHE.get(cacheKey);
        if (!cached || (cached.promise && cached.promise !== promise)) return;
        this._data = cached.data && !cached.promise ? cached.data : data;
        this._error = null;
        this._lastFetch = cached?.fetchedAt || Date.now();
        this._lastRequestStartedAt = cached?.startedAt ?? this._lastFetch;
        this._syncSelectedLoadpoint();
        this._pruneStaleProfileDrafts();
      })
      .catch((err) => {
        if (cacheKey !== this._cacheKey() || generation !== this._loadGeneration) return;
        this._error = err?.message || 'EV API unavailable';
      })
      .finally(() => {
        if (generation !== this._loadGeneration) return;
        this._loading = false;
        this._scheduleRender();
      });
  }

  async _loadData(cacheKey = this._cacheKey()) {
    const generation = ++this._loadGeneration;
    this._loading = true;
    // The timer and request cadence both start before the API round trip.
    // Completion time remains available for the displayed update timestamp.
    const startedAt = Date.now();
    const request = this._fetchBundle();
    const previous = EV_PANEL_CACHE.get(cacheKey);
    EV_PANEL_CACHE.set(cacheKey, { ...(previous || {}), promise: request });
    try {
      const data = await request;
      if (generation !== this._loadGeneration || cacheKey !== this._cacheKey() || EV_PANEL_CACHE.get(cacheKey)?.promise !== request) return;
      this._data = data;
      this._error = null;
      this._lastFetch = Date.now();
      this._lastRequestStartedAt = startedAt;
      this._syncSelectedLoadpoint();
      this._pruneStaleProfileDrafts();
      EV_PANEL_CACHE.set(cacheKey, {
        data: this._data,
        fetchedAt: this._lastFetch,
        startedAt,
      });
    } catch (err) {
      if (generation !== this._loadGeneration) return;
      this._error = err?.message || 'EV API unavailable';
      const cached = EV_PANEL_CACHE.get(cacheKey);
      if (cached?.promise === request) {
        if (previous?.data) {
          EV_PANEL_CACHE.set(cacheKey, previous);
        } else {
          EV_PANEL_CACHE.delete(cacheKey);
        }
      }
    } finally {
      if (generation === this._loadGeneration) {
        this._loading = false;
        this._scheduleRender();
      }
    }
  }

  async _fetchBundle() {
    const status = await this._hass.callApi('GET', 'power_sync/ev/loadpoints/status');
    if (status?.success === false) {
      throw new Error(status.error || 'EV status API unavailable');
    }

    const [solar, price, scheduled, autoStatus, vehicleConfig, vehicles, sharedCharger, autoSettings, optimization, homePower] = await Promise.allSettled([
      this._hass.callApi('GET', EV_PANEL_PATHS.solar),
      this._hass.callApi('GET', EV_PANEL_PATHS.price),
      this._hass.callApi('GET', EV_PANEL_PATHS.scheduled),
      this._hass.callApi('GET', EV_PANEL_PATHS.autoStatus),
      this._hass.callApi('GET', EV_PANEL_PATHS.vehicleConfig),
      this._hass.callApi('GET', EV_PANEL_PATHS.vehicles),
      this._hass.callApi('GET', EV_PANEL_PATHS.sharedCharger),
      this._hass.callApi('GET', EV_PANEL_PATHS.autoSettings),
      this._hass.callApi('GET', EV_PANEL_PATHS.optimization),
      this._hass.callApi('GET', EV_PANEL_PATHS.homePower),
    ]);

    const modeErrors = [];
    const unwrap = (result, key, fallback) => {
      if (result.status !== 'fulfilled') {
        modeErrors.push(result.reason?.message || `${key} API unavailable`);
        return fallback;
      }
      if (result.value?.success === false) {
        modeErrors.push(result.value.error || `${key} API unavailable`);
        return fallback;
      }
      return result.value?.[key] || fallback;
    };

    let autoScheduleStatus = null;
    if (autoStatus.status === 'fulfilled' && autoStatus.value?.success !== false) {
      autoScheduleStatus = autoStatus.value;
    } else if (autoStatus.status === 'fulfilled') {
      modeErrors.push(autoStatus.value?.error || 'auto schedule API unavailable');
    } else {
      modeErrors.push(autoStatus.reason?.message || 'auto schedule API unavailable');
    }

    return {
      status,
      solarConfig: unwrap(solar, 'config', {}),
      priceSettings: unwrap(price, 'settings', {}),
      scheduledSettings: unwrap(scheduled, 'settings', {}),
      autoStatus: autoScheduleStatus,
      autoSettings: unwrap(autoSettings, 'settings', null),
      vehicleConfigs: unwrap(vehicleConfig, 'configs', []),
      // A failed read is not "no saved cars".
      vehicleConfigsLoaded: vehicleConfig.status === 'fulfilled' && Array.isArray(vehicleConfig.value?.configs),
      teslaSetupAvailable: vehicleConfig.status === 'fulfilled' && vehicleConfig.value?.tesla_setup_available === true,
      vehicles: unwrap(vehicles, 'vehicles', []),
      sharedCharger: unwrap(sharedCharger, 'shared_charger', null),
      // Optional: older integrations have no ev_return; never an error.
      evReturn: optimization.status === 'fulfilled' ? (optimization.value?.ev_return || {}) : {},
      // Optional: integrations without the shared circuit setting hide the card.
      sharedCircuit: _sharedCircuitFrom(homePower),
      modeErrors,
      fetchedAt: new Date().toISOString(),
    };
  }

  _scheduleRender() {
    if (this._renderQueued) return;
    this._renderQueued = true;
    requestAnimationFrame(() => {
      this._renderQueued = false;
      this._render();
    });
  }

  _scheduleRenderIfChanged() {
    const signature = this._renderSignature();
    if (signature !== this._lastRenderSignature) {
      this._scheduleRender();
    }
  }

  _renderSignature() {
    const width = this.getBoundingClientRect().width || 0;
    return JSON.stringify({
      width: width < 560 ? 'compact' : 'wide',
      data: this._data,
      error: this._error,
      notice: this._notice,
      loading: this._loading,
      savingKey: this._savingKey,
      selected: this._selectedLoadpointId,
      duration: this._durationMinutes,
      policy: this._policy,
      preserveHomeBattery: this._preserveHomeBattery,
      modesExpanded: this._modesExpanded,
      fetched: this._lastFetch,
    });
  }

  _loadpoints() {
    return Array.isArray(this._data?.status?.loadpoints) ? this._data.status.loadpoints : [];
  }

  _bydVehicles(brand = 'byd') {
    const configsByVehicleId = new Map(
      (this._data?.vehicleConfigs || []).map((config) => [
        String(config?.vehicle_id || '').trim().toLowerCase(),
        config,
      ]),
    );
    return (this._data?.vehicles || [])
      .filter((vehicle) => String(vehicle?.brand || '').toLowerCase() === brand)
      .map((vehicle) => {
        const vehicleId = String(vehicle?.vehicle_id || vehicle?.id || '').trim();
        const config = configsByVehicleId.get(vehicleId.toLowerCase()) || {};
        // Only a manual override in the stored profile outranks the
        // provider's own capacity on the discovered vehicle row.
        const manual = config.battery_capacity_kwh != null;
        const primary = manual ? config : vehicle;
        const secondary = manual ? vehicle : config;
        return {
          ...vehicle,
          vehicle_id: vehicleId,
          config,
          effective_battery_capacity_kwh: primary.effective_battery_capacity_kwh
            ?? secondary.effective_battery_capacity_kwh,
          battery_capacity_source: primary.battery_capacity_source
            || secondary.battery_capacity_source
            || 'default_estimate',
        };
      })
      .filter((vehicle) => vehicle.vehicle_id);
  }

  _selectedLoadpoint() {
    const loadpoints = this._loadpoints();
    return loadpoints.find((lp) => lp.loadpoint_id === this._selectedLoadpointId) || loadpoints[0] || null;
  }

  _syncSelectedLoadpoint() {
    const loadpoints = this._loadpoints();
    if (loadpoints.length === 0) {
      this._selectedLoadpointId = null;
      return;
    }
    if (!this._selectedLoadpointId || !loadpoints.some((lp) => lp.loadpoint_id === this._selectedLoadpointId)) {
      this._selectedLoadpointId = loadpoints[0].loadpoint_id;
    }
  }

  _ownerConflict(loadpoint) {
    if (!loadpoint || loadpoint.owner !== 'powersync') return false;
    const ownerMode = String(loadpoint.owner_mode || '');
    return !!ownerMode && !ownerMode.startsWith('manual');
  }

  _canStart(loadpoint) {
    // Manual Start is an explicit takeover. Backend ownership arbitration
    // remains authoritative for all safety and availability checks.
    const shared = this._data?.sharedCharger;
    if (loadpoint?.loadpoint_id === 'generic_ev' && shared?.enabled && !shared.selected_vehicle_id) return false;
    // A switch-only generic charger has no plug sensor; its "off" state does
    // not mean the car is unplugged, so Start stays available.
    return !!loadpoint && (loadpoint.connected || loadpoint.plug_state_known === false) && !this._savingKey;
  }

  _canStop(loadpoint) {
    return !!loadpoint && !this._savingKey && (loadpoint.owner === 'powersync' || loadpoint.actual_charging || loadpoint.quick_control);
  }

  _render() {
    this._lastRenderSignature = this._renderSignature();
    this._syncSelectedLoadpoint();
    const hasApi = !!(this._hass && typeof this._hass.callApi === 'function');
    const loadpoints = this._loadpoints();
    const selected = this._selectedLoadpoint();
    const conflict = this._ownerConflict(selected);
    const canStart = this._canStart(selected);
    const canStop = this._canStop(selected);

    const active = this.shadowRoot.activeElement;
    const focus = active?._evFieldKey ? { key: active._evFieldKey, start: active.selectionStart, end: active.selectionEnd } : null;
    this.shadowRoot.innerHTML = `
      <style>
        ha-card {
          padding: 16px;
          overflow: hidden;
        }
        .header {
          display: flex;
          justify-content: space-between;
          align-items: flex-start;
          gap: 12px;
          margin-bottom: 12px;
        }
        .title {
          margin: 0;
          color: var(--primary-text-color);
          font-size: 18px;
          font-weight: 800;
          line-height: 1.2;
          letter-spacing: 0;
        }
        .subtitle {
          margin-top: 4px;
          color: var(--secondary-text-color);
          font-size: 12px;
          line-height: 1.3;
          font-weight: 600;
        }
        button {
          font: inherit;
          letter-spacing: 0;
        }
        .icon-button {
          flex: 0 0 auto;
          width: 34px;
          height: 34px;
          border: 1px solid var(--divider-color);
          border-radius: 8px;
          background: var(--ha-card-background, var(--card-background-color, #fff));
          color: var(--primary-text-color);
          cursor: pointer;
          display: grid;
          place-items: center;
        }
        .icon-button[disabled],
        .command[disabled],
        .segment button[disabled] {
          opacity: 0.48;
          cursor: not-allowed;
        }
        .icon-button ha-icon {
          width: 19px;
          height: 19px;
        }
        .notice {
          margin: 0 0 12px;
          padding: 10px 12px;
          border-radius: 8px;
          color: var(--secondary-text-color);
          background: rgba(127, 127, 127, 0.08);
          border: 1px solid var(--divider-color);
          font-size: 12px;
          line-height: 1.35;
        }
        .notice.warn {
          color: var(--warning-color, #ff9800);
          background: rgba(255, 152, 0, 0.10);
          border-color: rgba(255, 152, 0, 0.32);
        }
        .notice.error {
          color: var(--error-color, #db4437);
          background: rgba(219, 68, 55, 0.10);
          border-color: rgba(219, 68, 55, 0.32);
        }
        .status {
          display: grid;
          grid-template-columns: minmax(0, 1fr) auto;
          gap: 12px;
          align-items: start;
          padding: 12px;
          border-radius: 8px;
          border: 1px solid var(--divider-color);
          background: rgba(127, 127, 127, 0.055);
          margin-bottom: 12px;
        }
        .planned-window {
          margin-top: 8px;
          padding: 8px 9px;
          border-left: 3px solid #7E57C2;
          border-radius: 5px;
          background: rgba(126, 87, 194, 0.08);
          color: var(--secondary-text-color);
          font-size: 12px;
          line-height: 1.4;
        }
        .loadpoint-name {
          margin: 0 0 5px;
          color: var(--primary-text-color);
          font-size: 16px;
          font-weight: 800;
          line-height: 1.2;
          letter-spacing: 0;
          overflow-wrap: anywhere;
        }
        .state-line {
          color: var(--secondary-text-color);
          font-size: 12px;
          line-height: 1.35;
          font-weight: 600;
        }
        .delay-status {
          display: flex;
          align-items: center;
          gap: 5px;
          margin-top: 5px;
          color: var(--warning-color, #ff9800);
          font-size: 12px;
          font-weight: 700;
          line-height: 1.3;
        }
        .delay-status ha-icon {
          flex: 0 0 auto;
          width: 16px;
          height: 16px;
        }
        .pill {
          display: inline-flex;
          align-items: center;
          justify-content: center;
          min-width: 78px;
          padding: 6px 8px;
          border-radius: 999px;
          color: var(--primary-text-color);
          background: rgba(127, 127, 127, 0.10);
          border: 1px solid var(--divider-color);
          font-size: 11px;
          font-weight: 800;
          line-height: 1;
          text-transform: uppercase;
        }
        .pill.on {
          color: var(--success-color, #2e7d32);
          background: rgba(76, 175, 80, 0.12);
          border-color: rgba(76, 175, 80, 0.35);
        }
        .pill.warn {
          color: var(--warning-color, #ff9800);
          background: rgba(255, 152, 0, 0.12);
          border-color: rgba(255, 152, 0, 0.35);
        }
        .metrics {
          display: grid;
          grid-template-columns: repeat(4, minmax(0, 1fr));
          gap: 8px;
          margin: 10px 0 0;
        }
        .metric {
          min-width: 0;
          padding: 8px;
          border-radius: 8px;
          background: var(--ha-card-background, var(--card-background-color, #fff));
          border: 1px solid var(--divider-color);
        }
        .metric-label {
          color: var(--secondary-text-color);
          font-size: 10px;
          font-weight: 800;
          line-height: 1.1;
          text-transform: uppercase;
        }
        .metric-value {
          margin-top: 4px;
          color: var(--primary-text-color);
          font-size: 14px;
          font-weight: 800;
          line-height: 1.15;
          overflow-wrap: anywhere;
        }
        .controls {
          display: grid;
          gap: 10px;
          margin-bottom: 14px;
        }
        .control-row {
          display: grid;
          grid-template-columns: repeat(2, minmax(0, 1fr));
          gap: 8px;
        }
        .control-field {
          min-width: 0;
        }
        label {
          display: block;
          margin: 0 0 4px;
          color: var(--secondary-text-color);
          font-size: 11px;
          font-weight: 800;
          line-height: 1.1;
          text-transform: uppercase;
        }
        select,
        input {
          box-sizing: border-box;
          width: 100%;
          min-height: 36px;
          border: 1px solid var(--divider-color);
          border-radius: 8px;
          background: var(--ha-card-background, var(--card-background-color, #fff));
          color: var(--primary-text-color);
          padding: 7px 9px;
          font: inherit;
          font-size: 13px;
          letter-spacing: 0;
        }
        input[type="checkbox"] {
          width: 18px;
          min-height: 18px;
          height: 18px;
          padding: 0;
        }
        .segment {
          display: grid;
          grid-template-columns: repeat(3, minmax(0, 1fr));
          gap: 6px;
        }
        .segment button {
          min-height: 38px;
          padding: 7px 8px;
          border: 1px solid var(--divider-color);
          border-radius: 8px;
          background: var(--ha-card-background, var(--card-background-color, #fff));
          color: var(--primary-text-color);
          cursor: pointer;
          font-size: 12px;
          font-weight: 800;
          line-height: 1.15;
          overflow-wrap: anywhere;
        }
        .segment button.active {
          color: var(--text-primary-color, #fff);
          background: var(--primary-color, #03a9f4);
          border-color: var(--primary-color, #03a9f4);
        }
        .commands {
          display: grid;
          grid-template-columns: repeat(3, minmax(0, 1fr));
          gap: 8px;
        }
        .command {
          min-height: 40px;
          border: 1px solid var(--divider-color);
          border-radius: 8px;
          background: var(--ha-card-background, var(--card-background-color, #fff));
          color: var(--primary-text-color);
          cursor: pointer;
          display: inline-flex;
          align-items: center;
          justify-content: center;
          gap: 7px;
          padding: 8px 10px;
          font-size: 13px;
          font-weight: 800;
          line-height: 1.1;
        }
        .command ha-icon {
          width: 18px;
          height: 18px;
        }
        .command.primary {
          color: var(--text-primary-color, #fff);
          background: var(--primary-color, #03a9f4);
          border-color: var(--primary-color, #03a9f4);
        }
        .command.danger {
          color: var(--error-color, #db4437);
          background: rgba(219, 68, 55, 0.08);
          border-color: rgba(219, 68, 55, 0.32);
        }
        .modes-toggle {
          box-sizing: border-box;
          width: 100%;
          min-height: 42px;
          margin-top: 16px;
          padding: 8px 10px;
          display: grid;
          grid-template-columns: auto minmax(0, 1fr) auto;
          align-items: center;
          gap: 8px;
          border: 1px solid var(--divider-color);
          border-radius: 8px;
          background: rgba(127, 127, 127, 0.055);
          color: var(--primary-text-color);
          cursor: pointer;
          text-align: left;
        }
        .modes-toggle ha-icon {
          width: 19px;
          height: 19px;
          color: var(--primary-color, #03a9f4);
        }
        .modes-toggle:focus-visible {
          outline: 2px solid var(--primary-color, #03a9f4);
          outline-offset: 2px;
        }
        .modes-toggle-label {
          font-size: 13px;
          font-weight: 800;
          line-height: 1.2;
          text-transform: uppercase;
        }
        .modes-summary {
          min-width: 0;
          color: var(--secondary-text-color);
          font-size: 11px;
          font-weight: 700;
          line-height: 1.2;
          overflow-wrap: anywhere;
          text-align: right;
        }
        .mode-grid {
          display: grid;
          grid-template-columns: repeat(2, minmax(0, 1fr));
          gap: 10px;
          margin-top: 10px;
        }
        .mode-grid[hidden] {
          display: none;
        }
        .mode-card {
          min-width: 0;
          border: 1px solid var(--divider-color);
          border-radius: 8px;
          padding: 10px;
          background: rgba(127, 127, 127, 0.045);
        }
        .mode-head {
          display: grid;
          grid-template-columns: auto minmax(0, 1fr) auto;
          align-items: center;
          gap: 8px;
          margin-bottom: 9px;
        }
        .mode-head ha-icon {
          width: 19px;
          height: 19px;
          color: var(--primary-color, #03a9f4);
        }
        .mode-title {
          color: var(--primary-text-color);
          font-size: 13px;
          font-weight: 800;
          line-height: 1.15;
          overflow-wrap: anywhere;
        }
        .mode-fields {
          display: grid;
          grid-template-columns: repeat(2, minmax(0, 1fr));
          gap: 8px;
        }
        .field.check {
          display: flex;
          align-items: center;
          gap: 8px;
          min-height: 36px;
        }
        .field.check label {
          margin: 0;
          text-transform: none;
          font-size: 12px;
        }
        .mode-actions {
          display: flex;
          justify-content: flex-end;
          margin-top: 9px;
        }
        .mode-actions .command {
          min-height: 34px;
          font-size: 12px;
          padding: 7px 9px;
        }
        .smart-list {
          display: grid;
          gap: 8px;
        }
        .smart-row {
          display: grid;
          grid-template-columns: minmax(0, 1fr) auto;
          align-items: center;
          gap: 8px;
          min-width: 0;
          padding: 8px;
          border-radius: 8px;
          border: 1px solid var(--divider-color);
          background: var(--ha-card-background, var(--card-background-color, #fff));
        }
        .smart-name {
          color: var(--primary-text-color);
          font-size: 13px;
          font-weight: 800;
          line-height: 1.2;
          overflow-wrap: anywhere;
        }
        .smart-meta {
          margin-top: 3px;
          color: var(--secondary-text-color);
          font-size: 11px;
          font-weight: 600;
          line-height: 1.25;
        }
        .away-threshold {
          display: grid;
          gap: 4px;
          margin-top: 8px;
          font-size: 13px;
        }
        .away-threshold input { width: 100%; }
        .capacity-editor {
          display: flex;
          align-items: end;
          flex-wrap: wrap;
          gap: 6px;
          margin-top: 7px;
        }
        .capacity-editor label {
          display: grid;
          gap: 3px;
          color: var(--secondary-text-color);
          font-size: 10px;
          font-weight: 700;
        }
        .capacity-editor input {
          box-sizing: border-box;
          width: 92px;
          min-height: 32px;
          padding: 5px 7px;
          border: 1px solid var(--divider-color);
          border-radius: 7px;
          background: var(--ha-card-background, var(--card-background-color, #fff));
          color: var(--primary-text-color);
        }
        .capacity-editor .command {
          min-height: 32px;
          padding: 5px 8px;
          font-size: 11px;
        }
        .byd-vehicles {
          display: grid;
          gap: 8px;
          margin: 0 0 14px;
        }
        .byd-title {
          color: var(--primary-text-color);
          font-size: 14px;
          font-weight: 800;
        }
        .byd-subtitle {
          color: var(--secondary-text-color);
          font-size: 11px;
          font-weight: 600;
          line-height: 1.35;
        }
        .circuit-card {
          margin: 0 0 14px;
        }
        .circuit-card .mode-head {
          grid-template-columns: auto minmax(0, 1fr) auto;
        }
        .circuit-summary {
          color: var(--secondary-text-color);
          font-size: 12px;
          font-weight: 700;
          white-space: nowrap;
        }
        label.circuit-row {
          margin: 0;
          text-transform: none;
          line-height: 1.2;
          cursor: pointer;
          display: flex;
          align-items: center;
          justify-content: space-between;
          gap: 12px;
          min-height: 44px;
        }
        .circuit-row .circuit-label {
          display: block;
          color: var(--primary-text-color);
          font-size: 14px;
          font-weight: 700;
        }
        .circuit-row .circuit-sub {
          margin-top: 2px;
          color: var(--secondary-text-color);
          font-size: 12px;
          font-weight: 500;
          line-height: 1.35;
        }
        input.circuit-switch {
          box-sizing: border-box;
          min-height: 28px;
          padding: 0;
          appearance: none;
          -webkit-appearance: none;
          position: relative;
          flex: none;
          width: 46px;
          height: 28px;
          margin: 0;
          border: 0;
          border-radius: 14px;
          background: rgba(127, 127, 127, 0.35);
          cursor: pointer;
          transition: background 0.15s ease;
        }
        input.circuit-switch::after {
          content: "";
          position: absolute;
          top: 3px;
          left: 3px;
          width: 22px;
          height: 22px;
          border-radius: 50%;
          background: #fff;
          box-shadow: 0 1px 3px rgba(0, 0, 0, 0.3);
          transition: transform 0.15s ease;
        }
        input.circuit-switch:checked {
          background: var(--success-color, #43a047);
        }
        input.circuit-switch:checked::after {
          transform: translateX(18px);
        }
        input.circuit-switch:focus-visible {
          outline: 2px solid var(--primary-color, #03a9f4);
          outline-offset: 2px;
        }
        input.circuit-switch:disabled {
          opacity: 0.5;
          cursor: wait;
        }
        .circuit-limit {
          display: flex;
          align-items: flex-end;
          gap: 8px;
          margin-top: 8px;
          padding-top: 10px;
          border-top: 1px solid var(--divider-color);
        }
        .circuit-limit .field {
          flex: 1;
          min-width: 0;
        }
        .circuit-limit .command {
          min-height: 38px;
        }
        .byd-vehicle {
          display: grid;
          gap: 9px;
          padding: 10px;
          border: 1px solid var(--divider-color);
          border-radius: 8px;
          background: rgba(127, 127, 127, 0.055);
        }
        details[data-car] > summary {
          cursor: pointer;
          padding: 6px 0;
        }
        .byd-vehicle-head {
          display: flex;
          justify-content: space-between;
          gap: 8px;
          align-items: start;
        }
        .byd-metrics {
          margin: 0;
        }
        .departure-editor {
          grid-column: 1 / -1;
          padding-top: 8px;
          border-top: 1px solid var(--divider-color);
        }
        .smart-editor {
          grid-column: 1 / -1;
          display: grid;
          gap: 8px;
          padding-top: 8px;
          border-top: 1px solid var(--divider-color);
        }
        .smart-editor [hidden] {
          display: none !important;
        }
        .smart-part {
          display: grid;
          gap: 4px;
        }
        .smart-pair {
          display: grid;
          grid-template-columns: repeat(2, minmax(0, 1fr));
          align-items: end;
          gap: 8px;
        }
        .smart-actions {
          display: flex;
          flex-wrap: wrap;
          justify-content: flex-end;
          align-items: center;
          gap: 8px;
        }
        .departure-title {
          margin-bottom: 6px;
          color: var(--secondary-text-color);
          font-size: 10px;
          font-weight: 800;
          text-transform: uppercase;
        }
        .departure-grid {
          display: grid;
          grid-template-columns: repeat(auto-fit, minmax(145px, 1fr));
          gap: 6px;
        }
        .departure-grid label {
          display: grid;
          gap: 3px;
          color: var(--secondary-text-color);
          font-size: 10px;
          font-weight: 700;
        }
        .departure-grid input {
          box-sizing: border-box;
          width: 100%;
          min-width: 0;
          min-height: 32px;
          padding: 5px 6px;
          border: 1px solid var(--divider-color);
          border-radius: 7px;
          background: var(--ha-card-background, var(--card-background-color, #fff));
          color: var(--primary-text-color);
        }
        .departure-actions {
          display: flex;
          flex-wrap: wrap;
          gap: 6px;
          margin-top: 7px;
        }
        .departure-actions .command {
          min-height: 32px;
          padding: 5px 8px;
          font-size: 11px;
        }
        .mode-card.wide {
          grid-column: 1 / -1;
        }
        .field-help,
        .source-help {
          margin-top: 4px;
          color: var(--secondary-text-color);
          font-size: 11px;
          font-weight: 600;
          line-height: 1.35;
          text-transform: none;
        }
        .source-help {
          margin-top: 0;
        }
        .unit-input {
          display: flex;
          align-items: center;
          gap: 6px;
        }
        .unit-input input {
          flex: 1 1 auto;
          min-width: 0;
        }
        .unit {
          flex: 0 0 auto;
          color: var(--secondary-text-color);
          font-size: 12px;
          font-weight: 700;
          white-space: nowrap;
        }
        .smart-toggle[aria-pressed="true"] {
          color: var(--success-color, #2e7d32);
          border-color: rgba(76, 175, 80, 0.45);
        }
        .command:focus-visible,
        .segment button:focus-visible,
        select:focus-visible,
        input:focus-visible {
          outline: 2px solid var(--primary-color, #03a9f4);
          outline-offset: 1px;
        }
        @media (max-width: 560px) {
          .status,
          .control-row,
          .commands,
          .mode-grid {
            grid-template-columns: 1fr;
          }
          .metrics {
            grid-template-columns: repeat(2, minmax(0, 1fr));
          }
          .segment {
            grid-template-columns: 1fr;
          }
          .departure-grid {
            grid-template-columns: repeat(2, minmax(0, 1fr));
          }
          .smart-pair {
            grid-template-columns: 1fr;
          }
        }
      </style>
      <ha-card>
        <div class="header">
          <div>
            <h2 class="title">EV Charging</h2>
            <div class="subtitle">${this._subtitle()}</div>
          </div>
          <button class="icon-button" data-action="refresh" title="Refresh EV status" aria-label="Refresh EV status" ${this._loading ? 'disabled' : ''}>
            <ha-icon icon="mdi:refresh"></ha-icon>
          </button>
        </div>
        ${!hasApi ? this._noticeHtml('error', 'Home Assistant API access is unavailable for this dashboard card.') : ''}
        ${this._error ? this._noticeHtml('error', this._error) : ''}
        ${this._notice ? this._noticeHtml(this._notice.type, this._notice.message) : ''}
        ${this._notice?.conflicts?.length ? '<button class="command" data-discard-conflict>Discard conflicting edits and refresh</button>' : ''}
        ${this._data?.modeErrors?.length ? this._noticeHtml('warn', this._data.modeErrors.join(' | ')) : ''}
        ${this._loading && !this._data ? this._noticeHtml('', 'Loading EV status...') : ''}
        ${loadpoints.length === 0 && this._data ? this._noticeHtml('warn', 'No EV loadpoints detected. Configure EV charging in PowerSync options or the mobile app.') : ''}
        ${selected ? this._statusHtml(selected, conflict) : ''}
        ${selected ? this._controlsHtml(loadpoints, selected, canStart, canStop) : ''}
        ${selected && !selected.connected && selected.plug_state_known !== false ? this._noticeHtml('warn', 'EV is disconnected. Start is disabled until the charger reports a connected vehicle.') : ''}
        ${selected && !selected.connected && selected.plug_state_known === false ? this._noticeHtml('', 'No connector status sensor is configured, so PowerSync cannot tell whether the car is plugged in. Start turns the charger switch on.') : ''}
        ${conflict ? this._noticeHtml('warn', `${this._ownerLabel(selected.owner_mode)} currently controls this loadpoint. Manual Start will take over.`) : ''}
        ${this._sharedChargerHtml()}
        ${this._awayCarsHtml()}
        ${this._bydVehiclesHtml()}
        ${this._carSettingsHtml()}
        ${this._sharedCircuitHtml(loadpoints.length)}
        ${this._modeSectionsHtml()}
      </ha-card>
    `;

    this._bindSettingDrafts(focus);
    this._attachEvents();
    this._syncDelayTimerTick();
  }

  _subtitle() {
    if (!this._data?.fetchedAt) return 'Status and runtime controls';
    const date = new Date(this._data.fetchedAt);
    if (Number.isNaN(date.getTime())) return 'Status and runtime controls';
    return `Updated ${date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
  }

  _noticeHtml(type, message) {
    const cls = type ? ` ${type}` : '';
    return `<div class="notice${cls}">${this._escHtml(message)}</div>`;
  }

  _statusHtml(loadpoint, conflict) {
    const stateClass = loadpoint.actual_charging ? 'on' : (conflict || loadpoint.blocking_reason ? 'warn' : '');
    const stateText = loadpoint.actual_charging
      ? 'Charging'
      : (loadpoint.connected ? 'Connected' : (loadpoint.plug_state_known === false ? 'Charger off' : 'Disconnected'));
    const countdown = this._countdown(loadpoint.expires_at);
    const owner = this._ownerLabel(loadpoint.owner_mode || loadpoint.owner || 'idle');
    const source = this._sourceLabel(loadpoint);
    return `
      <div class="status">
        <div>
          <h3 class="loadpoint-name">${this._escHtml(this._loadpointLabel(loadpoint))}</h3>
          <div class="state-line">${this._escHtml(owner)}${source ? ` | ${this._escHtml(source)}` : ''}${countdown ? ` | ${this._escHtml(countdown)}` : ''}</div>
          ${this._smartSchedulePlanHtml(loadpoint)}
          ${this._smartScheduleSuggestionsHtml(loadpoint)}
          ${this._delayTimerHtml(loadpoint)}
          ${loadpoint.blocking_reason ? `<div class="state-line">${this._escHtml(loadpoint.blocking_reason)}</div>` : ''}
          <div class="metrics">
            ${this._metric('Power', this._kw(loadpoint.current_power_kw))}
            ${this._metric('Amps', this._amps(loadpoint.current_amps, loadpoint))}
            ${this._metric('SoC', this._soc(loadpoint.soc))}
            ${this._metric('Source', source || '--')}
          </div>
        </div>
        <div class="pill ${stateClass}">${this._escHtml(stateText)}</div>
      </div>
    `;
  }

  _ownerLabel(ownerMode) {
    // This is intentionally display-only.  Raw owner_mode still flows to the
    // API and all ownership/arbitration checks use that unchanged token.
    return ownerMode === 'smart_schedule_solar_surplus'
      ? 'Smart Schedule (solar)'
      : this._title(ownerMode || 'idle');
  }

  _smartScheduleStateFor(loadpoint) {
    const states = this._data?.autoStatus?.states;
    const loadpointId = String(loadpoint?.loadpoint_id || '');
    if (!states || !loadpointId || !Object.prototype.hasOwnProperty.call(states, loadpointId)) return null;
    const state = states[loadpointId];
    // Do not match aliases, display labels, or the first available state.
    return state && String(state.vehicle_id || '') === loadpointId ? state : null;
  }

  _formatPlannedWindowTime(value) {
    const date = new Date(value || '');
    return Number.isNaN(date.getTime())
      ? 'unavailable local time'
      : date.toLocaleString([], {
          weekday: 'short', hour: '2-digit', minute: '2-digit',
          timeZoneName: 'short',
        });
  }

  _smartScheduleSuggestionsHtml(loadpoint) {
    const state = this._smartScheduleStateFor(loadpoint);
    const advice = state?.setting_suggestions;
    if (!advice || advice.status !== 'ready') return '';
    const vehicleId = String(loadpoint?.loadpoint_id || '');
    const suggestions = Array.isArray(advice.suggestions) ? advice.suggestions : [];
    const conflicts = Array.isArray(advice.conflicts) ? advice.conflicts : [];
    if (!suggestions.length && !conflicts.length) return '';
    const disabled = this._savingKey ? 'disabled' : '';
    const describe = (item) => {
      if (item.kind === 'departure_time') {
        return `${item.weekday_name}: leave ${item.suggested}${item.current ? ` (saved ${item.current})` : ''}, from ${item.sample_days} trips`;
      }
      if (item.kind === 'remove_departure') {
        return `${item.weekday_name}: no regular trip seen; remove the ${item.current} departure`;
      }
      if (item.kind === 'target_soc') {
        return `Target ${item.suggested}%${item.current != null ? ` (saved ${item.current}%)` : ''}: daily use is about ${item.typical_daily_use_soc}%`;
      }
      return '';
    };
    const conflictHtml = conflicts.map((conflict) => {
      const options = (conflict.options || []).map((option) => {
        const label = option.action === 'set_target_soc'
          ? `Set target to ${option.target_soc}%`
          : 'Allow grid after the battery floor';
        return `<button class="command" data-suggestion-option="${this._escAttr(vehicleId)}" data-option="${this._escAttr(JSON.stringify(option))}" ${disabled}>${this._escHtml(label)}</button>`;
      }).join('');
      return `<div class="planned-window" role="alert">${this._escHtml(conflict.message || '')}<div class="departure-actions">${options}</div></div>`;
    }).join('');
    const listHtml = suggestions.length ? `
      <details class="planned-window"><summary>Suggested from this car's trips (${suggestions.length})</summary>
        <ul>${suggestions.map((item) => `<li>${this._escHtml(describe(item))}</li>`).join('')}</ul>
        <div class="departure-actions">
          <button class="command" data-suggestion-accept="${this._escAttr(vehicleId)}" ${disabled}>Apply suggestions</button>
        </div>
        <div class="state-line">${advice.auto_apply ? 'Learning from trips is on for this car. Battery and grid changes always need your choice.' : 'Nothing changes until you apply.'}</div>
      </details>` : '';
    return `${conflictHtml}${listHtml}`;
  }

  _smartSchedulePlanHtml(loadpoint) {
    if (!this._data?.autoStatus) {
      return '<div class="planned-window" role="status">Smart Schedule plan data is unavailable.</div>';
    }
    const state = this._smartScheduleStateFor(loadpoint);
    if (!state) {
      return '<div class="planned-window" role="status">Smart Schedule plan is unavailable for this selected EV.</div>';
    }
    const presentation = state.plan_presentation;
    if (!state.enabled || presentation?.status === 'no_plan') {
      return '<div class="planned-window" role="status">No Smart Schedule window is planned for this EV.</div>';
    }
    if (presentation?.status === 'unmet') {
      const detail = presentation.reason ? ` ${this._escHtml(presentation.reason)}.` : '';
      return `<div class="planned-window" role="status">No Smart Schedule window fits before this EV's departure time.${detail} Check its departure time, target and maximum grid price.</div>`;
    }
    if (presentation?.status === 'stale') {
      return '<div class="planned-window" role="status">Smart Schedule plan is stale; waiting for a refreshed plan.</div>';
    }
    if (presentation?.status === 'charging') {
      const reason = presentation.reason ? `: ${this._escHtml(presentation.reason)}` : '';
      return `<div class="planned-window" role="status">Smart Schedule charging now${reason}</div>`;
    }
    const window = presentation?.window;
    if (!window || !window.start_time || !window.end_time) {
      return '<div class="planned-window" role="status">Smart Schedule plan data is unavailable for this EV.</div>';
    }
    const label = presentation.status === 'active' ? 'Smart Schedule window active' : 'Next Smart Schedule window';
    const source = this._title(window.source || 'unknown');
    return `<div class="planned-window" role="status" aria-label="${this._escAttr(`${label}: ${this._formatPlannedWindowTime(window.start_time)} to ${this._formatPlannedWindowTime(window.end_time)}, ${source}. Planned information only; it does not confirm a charger command.`)}">${this._escHtml(label)}: ${this._escHtml(this._formatPlannedWindowTime(window.start_time))}–${this._escHtml(this._formatPlannedWindowTime(window.end_time))} (${this._escHtml(source)}). Planned information only; charger measurements remain authoritative.</div>`;
  }

  // Saved cars, plus discovered Teslas that have no saved settings yet. BYD and
  // Geely rows are telemetry only, so they have nothing to set here.
  _carRows() {
    const same = (a, b) => !!a && !!b && String(a).toLowerCase() === String(b).toLowerCase();
    const provider = config => config.provider_only === true || /^(byd|geely)_/i.test(config.vehicle_id);
    const configs = (this._data?.vehicleConfigs || []).filter(config => config?.vehicle_id && !config.control_ignored);
    const vehicles = this._data?.vehicles || [];
    const rows = configs
      // A bridge's own saved settings win over the ones saved under its VIN.
      .filter(config => !provider(config) && !configs.some(other => other !== config && same(other.vehicle_id, config.ble_vehicle_id)))
      .map(config => ({ id: config.vehicle_id, name: config.display_name || config.vehicle_id, config }));
    // Without the Smart Schedule settings a first save could overwrite them.
    if (this._data?.vehicleConfigsLoaded && this._data.teslaSetupAvailable && this._data.autoSettings) {
      for (const vehicle of vehicles) {
        const id = vehicle?.vehicle_id || vehicle?.vin;
        if (!id || String(vehicle.brand || 'tesla').toLowerCase() !== 'tesla') continue;
        if (configs.some(config => [config.vehicle_id, config.ble_vehicle_id].some(known => same(known, id) || same(known, vehicle.vin)))) continue;
        rows.push({ id: String(id), name: vehicle.display_name || String(id), config: null });
      }
    }
    let primary = configs.some(config => !provider(config) && EV_CAR_FIELDS.priority.saved(config) === 1);
    return rows.map((row) => {
      const smart = this._smartSettings(row.id);
      const values = evCarValues(row.config, smart);
      if (!row.config) {
        values.priority = primary ? 2 : 1;
        primary = true;
      }
      return { ...row, smart, values };
    });
  }

  _carSettingsHtml() {
    const rows = this._carRows();
    if (!rows.length) return '';
    const shared = this._data?.sharedCharger?.enabled;
    const busy = this._savingKey ? 'disabled' : '';
    return `
      <div class="byd-vehicles" data-car-settings>
        <div class="byd-title">Car settings</div>
        <div class="byd-subtitle">Saved for each car and shared with the mobile app.</div>
        ${rows.map(({ id, name, config, values }, index) => {
          const attrs = (field) => `id="car-${index}-${field}" data-car-input="${this._escAttr(id)}" data-car-field="${field}" data-label="${this._escAttr(EV_CAR_FIELDS[field].label)}"`;
          const priorities = [[1, 'Primary'], [2, 'Secondary']];
          if (!priorities.some(([value]) => value === values.priority)) priorities.push([values.priority, `Priority ${values.priority}`]);
          const summary = config
            ? `Solar Charging ${values.solar_charging_enabled ? 'on' : 'off'} · ${priorities.find(([value]) => value === values.priority)[1]} · ${values.min_amps}–${values.max_amps} A`
            : 'Not saved yet';
          const title = shared && id === 'generic_ev' ? 'Shared charger' : evCarName(name);
          return `
            <details class="byd-vehicle" data-car="${this._escAttr(id)}" ${this._openCars.has(id) ? 'open' : ''}>
              <summary><span class="smart-name">${this._escHtml(title)}</span> <span class="smart-meta">${this._escHtml(summary)}</span></summary>
              ${config ? '' : '<div class="notice">Check these values, then select Save to set up this car.</div>'}
              <div class="field check">
                <input type="checkbox" ${attrs('solar_charging_enabled')} aria-describedby="car-${index}-solar-help" ${values.solar_charging_enabled ? 'checked' : ''}>
                <label for="car-${index}-solar_charging_enabled">Solar Charging</label>
              </div>
              <div class="field-help" id="car-${index}-solar-help">Lets automatic Solar Surplus charge this car. Solar Surplus must also be on under Modes.</div>
              <div class="field">
                <label for="car-${index}-priority">Priority</label>
                <select ${attrs('priority')} aria-describedby="car-${index}-priority-help">
                  ${priorities.map(([value, label]) => `<option value="${value}" ${value === values.priority ? 'selected' : ''}>${this._escHtml(label)}</option>`).join('')}
                </select>
                <div class="field-help" id="car-${index}-priority-help">The primary car gets spare solar first.</div>
              </div>
              <div class="smart-pair">
                ${['min_amps', 'max_amps', 'voltage'].map(field => `
                  <div class="field">
                    <label for="car-${index}-${field}">${EV_CAR_FIELDS[field].label} (${EV_CAR_FIELDS[field].unit})</label>
                    <input type="number" inputmode="numeric" min="${EV_CAR_FIELDS[field].min}" max="${EV_CAR_FIELDS[field].max}" step="1" ${attrs(field)} value="${this._escAttr(values[field])}">
                  </div>`).join('')}
                <div class="field">
                  <label for="car-${index}-phases">Phases</label>
                  <select ${attrs('phases')}>
                    ${[...new Set([1, 3, values.phases])].map(value => `<option value="${value}" ${value === values.phases ? 'selected' : ''}>${value === 1 ? 'Single' : value === 3 ? 'Three' : value}</option>`).join('')}
                  </select>
                </div>
              </div>
              <div class="field-help">Keep the maximum within your charger and circuit rating.</div>
              <button class="command" data-car-save="${this._escAttr(id)}" ${busy}>Save</button>
            </details>`;
        }).join('')}
      </div>`;
  }

  async _saveCar(vehicleId, rowAtRender) {
    const row = rowAtRender ?? this._carRows().find(item => item.id === vehicleId);
    if (!row) return false;
    const scope = 'car:' + vehicleId;
    const drafts = [...this._settingDrafts].filter(([, draft]) => draft.scope === scope);
    // An unedited saved car has nothing to write; a new one saves what is shown.
    if (row.config && !drafts.length) return false;
    const path = EV_PANEL_PATHS.vehicleConfig;
    const same = (a, b) => !!a && !!b && String(a).toLowerCase() === String(b).toLowerCase();
    const find = result => {
      if (!Array.isArray(result.configs)) throw new Error('Car settings are unavailable.');
      return result.configs.find(item => same(item.vehicle_id, vehicleId))
        ?? result.configs.find(item => same(item.ble_vehicle_id, vehicleId));
    };
    const values = record => evCarValues(record, row.smart);
    return this._settingsWrite(scope, `${evCarName(row.name)} settings saved and confirmed by Home Assistant.`, async request => {
      const edits = {};
      for (const input of this.shadowRoot.querySelectorAll('[data-car-input]')) {
        if (input.dataset.carInput !== vehicleId || !this._settingDrafts.has(input._evFieldKey)) continue;
        const key = input.dataset.carField;
        edits[key] = ['priority', 'phases'].includes(key) ? Number(input.value) : this._modeValue(input, key);
      }
      const latest = find(await request('GET', path));
      if (!row.config !== !latest) {
        throw new Error(latest ? 'This car was just set up somewhere else. Refresh and check its settings.' : 'This car no longer has saved settings. Refresh and try again.');
      }
      const current = latest ? values(latest) : row.values;
      for (const [, draft] of drafts) {
        this._checkSetting((draft.opened ?? row.values)[draft.field], current[draft.field], edits[draft.field], draft.field);
      }
      const patch = latest ? edits : { ...row.values, ...edits };
      const effective = { ...current, ...edits };
      if (('min_amps' in patch || 'max_amps' in patch) && effective.min_amps > effective.max_amps) {
        throw new Error('The minimum charge rate cannot be higher than the maximum.');
      }
      const payload = { vehicle_id: latest?.vehicle_id ?? vehicleId, ...patch };
      // Charging control reads either amps name, so never leave them different.
      for (const [key, { alias }] of Object.entries(EV_CAR_FIELDS)) {
        if (alias && key in patch && latest?.[alias] != null) payload[alias] = patch[key];
      }
      if (!latest) {
        payload.display_name = row.name;
        for (const key of EV_CAR_CARRIED) if (row.smart?.[key] != null) payload[key] = row.smart[key];
      }
      this._requirePatch(values((await request('POST', path, payload)).config), patch);
      const confirmed = find(await request('GET', path));
      if (!confirmed) throw new Error('The saved car settings could not be confirmed.');
      this._requirePatch(values(confirmed), patch);
      return values(confirmed);
    }, drafts);
  }

  // Mirrors the mobile app's Home Power card "Chargers share one circuit":
  // one switch, and the circuit limit once it is on.
  _sharedCircuitHtml(loadpointCount) {
    const circuit = this._data?.sharedCircuit;
    if (!circuit || (!loadpointCount && !circuit.enabled)) return '';
    const busy = !!this._savingKey;
    const summary = circuit.enabled ? `On · ${circuit.limit} A shared` : 'Off';
    const draft = this._sharedCircuitDraft ?? String(circuit.limit);
    const limit = Number(draft);
    const valid = Number.isInteger(limit) && limit >= SHARED_CIRCUIT_MIN_AMPS && limit <= SHARED_CIRCUIT_MAX_AMPS;
    return `
      <div class="mode-card circuit-card" data-shared-circuit>
        <div class="mode-head">
          <ha-icon icon="mdi:transit-connection-variant"></ha-icon>
          <div class="mode-title">Chargers share one circuit</div>
          <div class="circuit-summary">${this._escHtml(summary)}</div>
        </div>
        <label class="circuit-row" for="shared-circuit-enabled">
          <span>
            <span class="circuit-label">Share one circuit</span>
            <div class="circuit-sub">Splits one circuit's limit between cars.</div>
          </span>
          <input id="shared-circuit-enabled" class="circuit-switch" type="checkbox" role="switch" data-shared-circuit-toggle
            aria-label="Chargers share one circuit" ${circuit.enabled ? 'checked' : ''} ${busy ? 'disabled' : ''}>
        </label>
        ${circuit.enabled ? `
          <div class="circuit-limit">
            <div class="field">
              <label for="shared-circuit-limit">Circuit limit (A)</label>
              <input id="shared-circuit-limit" type="number" inputmode="numeric" min="${SHARED_CIRCUIT_MIN_AMPS}" max="${SHARED_CIRCUIT_MAX_AMPS}" step="1"
                data-shared-circuit-limit value="${this._escAttr(draft)}" aria-invalid="${valid ? 'false' : 'true'}" aria-describedby="shared-circuit-limit-help" ${busy ? 'disabled' : ''}>
            </div>
            <button class="command primary" data-shared-circuit-save ${busy || !valid || limit === circuit.limit ? 'disabled' : ''}>Save</button>
          </div>
          <div class="field-help" id="shared-circuit-limit-help">${valid
            ? 'Breaker or load-sharing limit, whichever is lower.'
            : `Enter a whole number from ${SHARED_CIRCUIT_MIN_AMPS} to ${SHARED_CIRCUIT_MAX_AMPS} A.`}</div>` : ''}
      </div>`;
  }

  async _saveSharedCircuit(patch) {
    const path = EV_PANEL_PATHS.homePower;
    const message = Object.hasOwn(patch, 'shared_circuit_enabled')
      ? `Chargers share one circuit turned ${patch.shared_circuit_enabled ? 'on' : 'off'} and confirmed by Home Assistant.`
      : `Shared circuit limit set to ${patch.shared_circuit_limit_amps} A and confirmed by Home Assistant.`;
    const saved = await this._settingsWrite('shared-circuit', message, async request => {
      this._requirePatch((await request('POST', path, patch)).settings, patch);
      const confirmed = (await request('GET', path)).settings;
      this._requirePatch(confirmed, patch);
      return confirmed;
    });
    if (saved) this._sharedCircuitDraft = null;
    return saved;
  }

  _sharedChargerHtml() {
    const shared = this._data?.sharedCharger;
    if (!shared?.available) return '';
    const profiles = shared.profiles || [];
    const selected = profiles.find((profile) => profile.id === shared.selected_vehicle_id);
    const disabled = this._savingKey || !shared.selection_allowed;
    return `
      <div class="byd-vehicles" data-shared-charger>
        <div class="byd-title">Shared charger vehicles</div>
        <div class="byd-subtitle">Choose the car before plugging it in. Each car keeps its own SOC, battery capacity and Smart Schedule.</div>
        ${shared.selection_block_reason ? this._noticeHtml('warn', shared.selection_block_reason) : ''}
        ${profiles.length ? `<div class="field"><label for="connected-vehicle">Connected vehicle</label>
          <select id="connected-vehicle" data-connected-vehicle ${disabled ? 'disabled' : ''}>
            <option value="">No vehicle selected</option>
            ${profiles.map((profile) => `<option value="${this._escAttr(profile.id)}" ${profile.id === shared.selected_vehicle_id ? 'selected' : ''}>${this._escHtml(profile.name)}</option>`).join('')}
          </select></div>` : ''}
        <details><summary>${selected ? 'Edit selected vehicle or add another' : 'Add a vehicle'}</summary>
          <div class="departure-grid">
            <label>Vehicle name<input data-shared-name maxlength="80" value="${this._escAttr(selected?.name || '')}"></label>
            <label>SOC entity<input data-shared-soc placeholder="sensor.car_battery_level" value="${this._escAttr(selected?.soc_entity || '')}"></label>
            <label>Usable capacity (kWh)<input data-shared-capacity type="number" min="1" max="250" step="any" value="${this._escAttr(selected?.battery_capacity_kwh || '')}"></label>
          </div>
          <div class="departure-actions">
            ${selected ? `<button class="command" data-shared-save="edit" ${disabled ? 'disabled' : ''}>Save vehicle</button>` : ''}
            <button class="command" data-shared-save="new" ${disabled ? 'disabled' : ''}>Add vehicle</button>
            ${selected ? `<button class="command" data-shared-delete="${this._escAttr(selected.id)}" ${disabled ? 'disabled' : ''}>Remove selected vehicle</button>` : ''}
          </div>
        </details>
      </div>`;
  }

  async _saveSharedVehicle(create, shared = this._data?.sharedCharger) {
    const name = this.shadowRoot.querySelector('[data-shared-name]')?.value.trim();
    const socEntity = this.shadowRoot.querySelector('[data-shared-soc]')?.value.trim();
    const capacity = Number(this.shadowRoot.querySelector('[data-shared-capacity]')?.value);
    if (!name || !/^(sensor|input_number)\.[a-z0-9_]+$/.test(socEntity || '') || !Number.isFinite(capacity) || capacity < 1 || capacity > 250) {
      this._notice = { type: 'error', message: 'Enter a vehicle name, SOC entity ID and capacity between 1 and 250 kWh.' };
      this._scheduleRender();
      return;
    }
    await this._runCommand('shared:save', EV_PANEL_PATHS.sharedCharger, {
      operation: 'save', vehicle_id: create ? null : shared.selected_vehicle_id,
      name, soc_entity: socEntity, battery_capacity_kwh: capacity,
    }, 'Vehicle saved. Select it before connecting, then set its Smart Schedule.', shared);
  }

  _awayCarsHtml() {
    const evReturn = this._data?.evReturn || {};
    const cars = Object.entries(evReturn).filter(([, car]) => car && car.away === true);
    if (!cars.length) return '';
    const configs = this._data?.vehicleConfigs || [];
    const same = (a, b) => !!a && !!b && String(a).toUpperCase() === String(b).toUpperCase();
    return `
      <div class="byd-vehicles away-cars">
        <div class="byd-title">Away cars</div>
        <div class="byd-subtitle">How each away car is treated in tonight's battery plan.</div>
        ${cars.map(([key, car]) => {
          const config = configs.find((item) => same(item.vehicle_id, key));
          const name = evCarName(config?.display_name || key);
          const facts = [
            Number.isFinite(car.distance_from_home_km) ? `${Math.round(car.distance_from_home_km)} km from home` : null,
            Number.isFinite(car.soc) ? `${Math.round(car.soc)}%` : null,
          ].filter(Boolean).join(' | ');
          const owner = String(car.source || '').startsWith('owner_');
          const threshold = evReturnThreshold(config?.return_prompt_threshold);
          const asked = car.question_sent_at && !owner
            ? `Asked at ${new Date(car.question_sent_at).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })}${Number.isFinite(car.question_value) ? ` (worth about $${car.question_value.toFixed(2)})` : ''}.`
            : '';
          return `
            <div class="byd-vehicle" data-away-car="${this._escAttr(key)}">
              <div class="byd-vehicle-head">
                <div>
                  <div class="smart-name">${this._escHtml(name)}</div>
                  <div class="smart-meta">${this._escHtml(facts)}</div>
                </div>
                <div class="pill ${car.counts_as_home_demand ? 'on' : 'warn'}">${car.counts_as_home_demand ? 'Planned' : 'Not planned'}</div>
              </div>
              <div class="smart-meta">${this._escHtml(EV_RETURN_SUMMARY[car.source] || car.reason || '')}</div>
              ${asked ? `<div class="smart-meta">${this._escHtml(asked)}</div>` : ''}
              <div class="capacity-editor">
                ${!['owner_home_tonight', 'owner_home_at', 'navigation'].includes(car.source) ? `<button class="command" data-ev-return="home_at" data-ev-return-vehicle="${this._escAttr(key)}" data-ev-return-entry="${this._escAttr(car.entry_id || '')}" ${this._savingKey || !car.entry_id ? 'disabled' : ''}>Home tonight</button>` : ''}
                ${car.source !== 'owner_not_home' ? `<button class="command" data-ev-return="not_home" data-ev-return-vehicle="${this._escAttr(key)}" data-ev-return-entry="${this._escAttr(car.entry_id || '')}" ${this._savingKey || !car.entry_id ? 'disabled' : ''}>Not home tonight</button>` : ''}
                ${owner ? `<button class="command" data-ev-return="auto" data-ev-return-vehicle="${this._escAttr(key)}" data-ev-return-entry="${this._escAttr(car.entry_id || '')}" ${this._savingKey || !car.entry_id ? 'disabled' : ''}>Back to automatic</button>` : ''}
              </div>
              ${config ? `
                <label class="away-threshold">Ask if it's coming home: <output data-return-threshold-label="${this._escAttr(config.vehicle_id)}">${this._escHtml(evReturnThresholdLabel(threshold))}</output>
                  <input type="range" min="0" max="10" step="0.5" value="${this._escAttr(threshold)}" data-return-threshold="${this._escAttr(config.vehicle_id)}" ${this._savingKey ? 'disabled' : ''}>
                </label>
                <div class="smart-meta">When it isn't clear whether this car is coming home, you get a notification if the answer could change tonight's plan by at least this much.</div>` : ''}
            </div>`;
        }).join('')}
      </div>
    `;
  }

  async _setEvReturn(entryId, vehicleId, mode) {
    if (this._savingKey || !this._hass || !entryId) return;
    this._savingKey = `ev-return:${vehicleId}`;
    this._notice = null;
    this._scheduleRender();
    try {
      await this._hass.callService('power_sync', 'set_ev_return', { entry_id: entryId, vehicle_id: vehicleId, mode });
      this._notice = { type: '', message: mode === 'auto' ? 'Back to automatic' : mode === 'home_at' ? 'Saved: home tonight' : 'Saved: not home tonight' };
      this._lastFetch = 0;
      this._lastRequestStartedAt = 0;
      EV_PANEL_CACHE.delete(this._cacheKey());
      await this._loadData(this._cacheKey());
    } catch (err) {
      this._notice = { type: 'error', message: err?.message || 'Could not save the answer' };
    } finally {
      this._savingKey = null;
      this._scheduleRender();
    }
  }

  _bydVehiclesHtml() {
    return [['byd', 'BYD'], ['geely', 'Geely']].map(([brand, label]) => {
      const vehicles = this._bydVehicles(brand);
      if (!vehicles.length) return '';
      return `
      <div class="byd-vehicles" data-provider-brand="${brand}">
        <div class="byd-title">${label} vehicles</div>
        <div class="byd-subtitle">Vehicle telemetry and usable-capacity configuration. Charging is controlled by your charger, not the ${label} connection.</div>
        ${vehicles.map((vehicle) => this._bydVehicleHtml(vehicle, label)).join('')}
      </div>
    `;
    }).join('');
  }

  _bydVehicleHtml(vehicle, label = 'BYD') {
    const vehicleId = vehicle.vehicle_id;
    const config = vehicle.config || {};
    const capacity = vehicle.effective_battery_capacity_kwh;
    const capacitySource = vehicle.battery_capacity_source || 'default_estimate';
    const manualCapacity = config.battery_capacity_kwh ?? '';
    const connected = vehicle.is_plugged_in ? 'Plugged in' : 'Unplugged';
    const charging = vehicle.charging_state || 'Unknown';
    const online = vehicle.is_online ? 'Online' : 'Offline';
    return `
      <div class="byd-vehicle" data-byd-vehicle="${this._escAttr(vehicleId)}">
        <div class="byd-vehicle-head">
          <div>
            <div class="smart-name">${this._escHtml(vehicle.display_name || vehicleId)}</div>
            <div class="smart-meta">${this._escHtml(vehicle.model || label)} | ${this._escHtml(online)} | ${this._escHtml(connected)} | ${this._escHtml(charging)}</div>
          </div>
          <div class="pill ${vehicle.is_online ? 'on' : 'warn'}">${this._escHtml(online)}</div>
        </div>
        <div class="metrics byd-metrics">
          ${this._metric('SoC', this._soc(vehicle.battery_level))}
          ${this._metric('Capacity', `${capacity ?? '--'} kWh`)}
          ${this._metric('Source', this._title(capacitySource))}
          ${this._metric('State', charging)}
        </div>
        <div class="capacity-editor">
          <label>Capacity override (kWh)
            <input type="number" min="1" max="250" step="any" inputmode="decimal" data-capacity-input="${this._escAttr(vehicleId)}" value="${this._escAttr(manualCapacity)}" placeholder="Automatic">
          </label>
          <button class="command" data-capacity-save="${this._escAttr(vehicleId)}" ${this._savingKey ? 'disabled' : ''}>Save</button>
          <button class="command" data-capacity-clear="${this._escAttr(vehicleId)}" ${this._savingKey || manualCapacity === '' ? 'disabled' : ''}>Clear</button>
        </div>
      </div>
    `;
  }

  _delayTimerHtml(loadpoint) {
    const timer = loadpoint?.delay_timer;
    const remainingSeconds = this._delayRemainingSeconds(timer);
    if (remainingSeconds === null) return '';
    const phase = timer?.phase === 'start' ? 'Start' : 'Stop';
    const label = String(timer?.label || `${phase} delay`).trim();
    const remaining = this._formatDelayRemaining(remainingSeconds);
    const reason = String(timer?.reason || '').trim();
    const accessibleLabel = `${label} running, ${remaining}${reason ? `. ${reason}` : ''}`;
    return `
      <div class="delay-status" data-delay-status data-delay-label="${this._escAttr(label)}" title="${this._escAttr(reason)}" aria-label="${this._escAttr(accessibleLabel)}">
        <ha-icon icon="mdi:timer-sand"></ha-icon>
        <span>${this._escHtml(label)} running · <span data-delay-remaining>${this._escHtml(remaining)}</span></span>
      </div>
    `;
  }

  _delayRemainingSeconds(timer) {
    const startedAt = new Date(timer?.started_at || '').getTime();
    const durationSeconds = Number(timer?.duration_seconds);
    if (Number.isFinite(startedAt) && Number.isFinite(durationSeconds)) {
      return Math.max(0, Math.ceil((startedAt + durationSeconds * 1000 - Date.now()) / 1000));
    }
    const initialRemaining = Number(timer?.remaining_seconds);
    if (!Number.isFinite(initialRemaining)) return null;
    const fetchedAt = new Date(this._data?.fetchedAt || '').getTime();
    const elapsedSeconds = Number.isFinite(fetchedAt)
      ? Math.max(0, Math.floor((Date.now() - fetchedAt) / 1000))
      : 0;
    return Math.max(0, Math.ceil(initialRemaining - elapsedSeconds));
  }

  _formatDelayRemaining(seconds) {
    const remaining = Math.max(0, Math.floor(Number(seconds) || 0));
    if (remaining <= 0) return 'Ending now';
    const minutes = Math.floor(remaining / 60);
    const trailingSeconds = remaining % 60;
    if (minutes > 0) return `${minutes}m ${String(trailingSeconds).padStart(2, '0')}s remaining`;
    return `${trailingSeconds}s remaining`;
  }

  _syncDelayTimerTick() {
    if (this._delayTimerTick) {
      window.clearInterval(this._delayTimerTick);
      this._delayTimerTick = null;
    }
    const status = this.shadowRoot.querySelector('[data-delay-status]');
    if (!status) return;

    const update = () => {
      const timer = this._selectedLoadpoint()?.delay_timer;
      const remainingSeconds = this._delayRemainingSeconds(timer);
      const target = status.querySelector('[data-delay-remaining]');
      if (remainingSeconds === null || !target) return;
      const remaining = this._formatDelayRemaining(remainingSeconds);
      target.textContent = remaining;
      const label = status.dataset.delayLabel || 'Delay';
      const reason = String(timer?.reason || '').trim();
      status.setAttribute('aria-label', `${label} running, ${remaining}${reason ? `. ${reason}` : ''}`);
      if (remainingSeconds <= 0 && this._delayTimerTick) {
        window.clearInterval(this._delayTimerTick);
        this._delayTimerTick = null;
      }
    };

    update();
    if (this._delayRemainingSeconds(this._selectedLoadpoint()?.delay_timer) > 0) {
      this._delayTimerTick = window.setInterval(update, 1000);
    }
  }

  _controlsHtml(loadpoints, selected, canStart, canStop) {
    const options = loadpoints.map((lp, index) => `
      <option value="${this._escAttr(lp.loadpoint_id)}" ${lp.loadpoint_id === selected.loadpoint_id ? 'selected' : ''}>
        ${this._escHtml(this._loadpointLabel(lp, index))}
      </option>
    `).join('');
    return `
      <div class="controls">
        <div class="control-row">
          <div class="control-field">
            <label for="ev-loadpoint">Loadpoint</label>
            <select id="ev-loadpoint" data-control="loadpoint">${options}</select>
          </div>
          <div class="control-field">
            <label for="ev-duration">Duration</label>
            <select id="ev-duration" data-control="duration">
              ${[30, 60, 120, 240, 360].map((minutes) => `<option value="${minutes}" ${minutes === this._durationMinutes ? 'selected' : ''}>${minutes < 60 ? `${minutes} min` : `${minutes / 60} hr`}</option>`).join('')}
            </select>
          </div>
        </div>
        <div class="segment" role="group" aria-label="Power source for a manual Start" aria-describedby="ev-source-help">
          ${this._policyButton('solar_only', 'Solar Only')}
          ${this._policyButton('limited_grid_solar', 'Limited Grid + Solar')}
          ${this._policyButton('full_grid_solar', 'Full Grid + Solar')}
        </div>
        <div class="source-help" id="ev-source-help">${this._escHtml(EV_MANUAL_SOURCE_HELP[this._policy] || '')}</div>
        ${this._policy === 'solar_only' ? '' : `
          <div class="field check">
            <input id="ev-keep-battery" type="checkbox" data-control="keep-battery" aria-describedby="ev-keep-battery-help" ${this._preserveHomeBattery ? 'checked' : ''} ${this._savingKey ? 'disabled' : ''}>
            <label for="ev-keep-battery">Keep home battery for the house</label>
          </div>
          <div class="source-help" id="ev-keep-battery-help">Stops the home battery supplying the car while this charge runs, so it charges from solar and the grid. The battery can still charge.</div>
        `}
        <div class="commands">
          <button class="command primary" data-action="start" ${canStart ? '' : 'disabled'} aria-describedby="ev-source-help">
            <ha-icon icon="mdi:play"></ha-icon><span>Start</span>
          </button>
          <button class="command danger" data-action="stop" ${canStop ? '' : 'disabled'}>
            <ha-icon icon="mdi:stop"></ha-icon><span>Stop</span>
          </button>
          <button class="command" data-action="boost" ${canStart ? '' : 'disabled'} aria-describedby="ev-boost-help">
            <ha-icon icon="mdi:flash"></ha-icon><span>Boost</span>
          </button>
        </div>
        <div class="source-help" id="ev-boost-help">Start charges ${this._escHtml(this._durationText())} using the selected source and takes over from automatic modes. Boost charges at full rate from any source for ${this._escHtml(this._durationText())}. Stop ends the charge PowerSync controls. Site import limits and charger safety checks still apply.</div>
      </div>
    `;
  }

  _policyButton(policy, label) {
    const active = this._policy === policy ? 'active' : '';
    return `<button class="${active}" data-policy="${policy}" aria-pressed="${this._policy === policy ? 'true' : 'false'}" ${this._savingKey ? 'disabled' : ''}>${this._escHtml(label)}</button>`;
  }

  _durationText() {
    const minutes = this._durationMinutes;
    return minutes < 60 ? `${minutes} minutes` : `${minutes / 60} hour${minutes === 60 ? '' : 's'}`;
  }

  _priceUnit() {
    return _priceMeta(this._hass, this._config?.importPriceEntity).minorPriceUnit;
  }

  _priceText(value) {
    const number = Number(value);
    if (value === null || value === undefined || value === '' || !Number.isFinite(number)) return '--';
    return `${number.toLocaleString(undefined, { maximumFractionDigits: 3 })} ${this._priceUnit()}`;
  }

  _modeSectionsHtml() {
    if (!this._data) return '';
    const expanded = this._modesExpanded;
    const unit = this._priceUnit();
    return `
      <button class="modes-toggle" data-action="toggle-modes" aria-expanded="${expanded ? 'true' : 'false'}" aria-controls="ev-mode-grid" title="${expanded ? 'Collapse' : 'Expand'} EV charging modes">
        <span class="modes-toggle-label">Modes</span>
        <span class="modes-summary">${this._escHtml(this._modeSummary())}</span>
        <ha-icon icon="mdi:chevron-${expanded ? 'up' : 'down'}"></ha-icon>
      </button>
      <div class="mode-grid" id="ev-mode-grid" ${expanded ? '' : 'hidden'}>
        ${this._modeCard(
          'solar',
          'Solar Surplus',
          'mdi:solar-power',
          this._data.solarConfig,
          [
            { key: 'enabled', label: 'Charge automatically from spare solar', type: 'checkbox' },
            { key: 'household_buffer_kw', min: 0, max: 5, label: 'Household buffer', unit: 'kW', type: 'number', step: 'any', help: 'Solar kept for the home before the car gets the rest.' },
            { key: 'max_export_price_cents', min: 0, max: 200, label: 'Skip when export credit is above', unit: unit, type: 'number', step: 'any', help: 'Feed-in (export) credit, not the grid import price. When exporting earns more, solar is exported instead.' },
            { key: 'home_battery_minimum', min: 0, max: 100, label: 'Home battery at least', unit: '%', type: 'number', step: '1' },
            { key: 'sustained_surplus_minutes', min: 1, max: 30, label: 'Start after surplus lasts', unit: 'min', type: 'number', step: '1' },
            { key: 'stop_delay_minutes', min: 1, max: 30, label: 'Stop after surplus ends for', unit: 'min', type: 'number', step: '1' },
            { key: 'stop_on_battery_discharge', label: 'Stop straight away if home battery is discharging', type: 'checkbox', help: 'For a Tesla set up as Tesla BLE (ESPHome) only. Skips the stop delay when spare solar is too low and the home battery is discharging. Ignored if PowerSync can also control the car through the cloud. Expect more stopping and starting on cloudy days.' },
          ],
          'Uses solar that would otherwise be exported. These thresholds apply to every car using Solar Surplus.',
        )}
        ${this._modeCard(
          'price',
          'Price Level',
          'mdi:cash-clock',
          this._data.priceSettings,
          [
            { key: 'enabled', label: 'Charge when the grid price is low', type: 'checkbox' },
            { key: 'recovery_soc', min: 0, max: 100, label: 'Recovery: car below', unit: '%', type: 'number', step: '1', help: 'Below this car charge level, charge when the price is at or below the recovery price.' },
            { key: 'recovery_price_cents', label: 'Recovery grid price at or below', unit: unit, type: 'number', step: 'any' },
            { key: 'opportunity_price_cents', label: 'Opportunity grid price at or below', unit: unit, type: 'number', step: 'any', help: 'At any charge level, charge when the import price is this low. Zero or negative values are allowed.' },
            { key: 'home_battery_minimum', min: 0, max: 100, label: 'Home battery at least', unit: '%', type: 'number', step: '1' },
            { key: 'preserve_home_battery', label: 'Keep home battery for the house', type: 'checkbox' },
            { key: 'no_grid_import', label: 'Limit grid import (car runs on solar and home battery)', type: 'checkbox' },
          ],
          'Price triggers compare the current grid import price. Upcoming eligible windows appear in the 24-hour optimiser plan. They are projections only; the live controller rechecks price, SOC, location, plug state, ownership, and safety before charging.',
        )}
        ${this._modeCard(
          'scheduled',
          'Scheduled Charging',
          'mdi:calendar-clock',
          this._data.scheduledSettings,
          [
            { key: 'enabled', label: 'Charge in a fixed daily window', type: 'checkbox' },
            { key: 'start_time', label: 'Window start (HA local time)', type: 'time' },
            { key: 'end_time', label: 'Window end (HA local time)', type: 'time' },
            { key: 'max_price_cents', label: 'Maximum grid price', unit: unit, type: 'number', step: 'any', help: 'Charging inside the window pauses while the import price is above this.' },
            { key: 'preserve_home_battery', label: 'Keep home battery for the house', type: 'checkbox' },
            { key: 'no_grid_import', label: 'Limit grid import (car runs on solar and home battery)', type: 'checkbox' },
          ],
        )}
        ${this._smartScheduleCard()}
      </div>
    `;
  }

  _modeSummary() {
    const enabledModes = [];
    if (this._data?.solarConfig?.enabled) enabledModes.push('Solar Surplus');
    if (this._data?.priceSettings?.enabled) enabledModes.push('Price Level');
    if (this._data?.scheduledSettings?.enabled) enabledModes.push('Scheduled');
    const smartSettings = this._data?.autoStatus?.settings || {};
    if (Object.values(smartSettings).some((vehicle) => !!vehicle?.enabled)) {
      enabledModes.push('Smart Schedule');
    }
    if (!enabledModes.length) return 'All off';
    return `${enabledModes.length} on: ${enabledModes.join(', ')}`;
  }

  _modeCard(kind, title, icon, settings, fields, description = '') {
    const enabled = !!settings?.enabled;
    const saving = this._savingKey === `mode:${kind}`;
    return `
      <div class="mode-card">
        <div class="mode-head">
          <ha-icon icon="${icon}"></ha-icon>
          <div class="mode-title">${this._escHtml(title)}</div>
          <div class="pill ${enabled ? 'on' : ''}">${enabled ? 'On' : 'Off'}</div>
        </div>
        ${description ? `<div class="notice">${this._escHtml(description)}</div>` : ''}
        <div class="mode-fields">
          ${fields.filter(field => kind !== 'solar' || !this._dashboardSettingsAvailable() || field.key === 'enabled').map((field) => this._fieldHtml(kind, settings || {}, field)).join('')}
        </div>
        <div class="mode-actions">
          ${kind === 'solar' && this._dashboardSettingsAvailable() ? '<button class="command" data-action="configure-solar" aria-haspopup="dialog"><ha-icon icon="mdi:cog"></ha-icon><span>Configure solar charging</span></button>' : ''}
          <button class="command" data-save-mode="${kind}" ${saving || this._savingKey ? 'disabled' : ''}>
            <ha-icon icon="mdi:content-save"></ha-icon><span>${saving ? 'Saving' : 'Save'}</span>
          </button>
        </div>
      </div>
    `;
  }

  _dashboardSettingsAvailable() {
    return this.getRootNode?.()?.host?.localName === 'power-sync-board';
  }

  _openSolarSettings(opener) {
    this.dispatchEvent(new CustomEvent('ps-settings-open', {
      bubbles: true, composed: true,
      detail: {
        row: {
          editor: 'solar', label: 'Automatic solar charging',
          help: 'Choose when spare solar can start an automatic charge.',
          tariffUnit: _priceMeta(this._hass, this._config?.exportPriceEntity).minorPriceUnit,
        },
        opener,
      },
    }));
  }

  _fieldHtml(kind, settings, field) {
    // Render an option only when this HA version returns it.
    if (!Object.hasOwn(settings, field.key) && field.key !== 'enabled') return '';
    const value = settings[field.key];
    const dataKey = `${kind}:${field.key}`;
    const helpId = field.help ? `${dataKey}:help` : '';
    const described = helpId ? ` aria-describedby="${this._escAttr(helpId)}"` : '';
    const help = helpId ? `<div class="field-help" id="${this._escAttr(helpId)}">${this._escHtml(field.help)}</div>` : '';
    if (field.type === 'checkbox') {
      return `
        <div class="field check">
          <input id="${this._escAttr(dataKey)}" type="checkbox" data-setting="${this._escAttr(dataKey)}" data-label="${this._escAttr(field.label)}" ${value ? 'checked' : ''}${described}>
          <label for="${this._escAttr(dataKey)}">${this._escHtml(field.label)}</label>
        </div>
        ${help}
      `;
    }
    const inputType = field.type || 'text';
    const bounds = (field.min == null ? '' : ` min="${this._escAttr(field.min)}"`) + (field.max == null ? '' : ` max="${this._escAttr(field.max)}"`);
    const step = field.step ? ` step="${this._escAttr(field.step)}"` : '';
    const input = `<input id="${this._escAttr(dataKey)}" type="${inputType}" data-setting="${this._escAttr(dataKey)}" data-label="${this._escAttr(field.label)}" value="${this._escAttr(value ?? '')}"${bounds}${step}${described}>`;
    return `
      <div class="field">
        <label for="${this._escAttr(dataKey)}">${this._escHtml(field.label)}${field.unit ? ` (${this._escHtml(field.unit)})` : ''}</label>
        ${field.unit ? `<div class="unit-input">${input}<span class="unit" aria-hidden="true">${this._escHtml(field.unit)}</span></div>` : input}
        ${help}
      </div>
    `;
  }

  _smartScheduleCard() {
    const settings = this._data?.autoSettings ?? this._data?.autoStatus?.settings ?? {};
    const vehicleConfigs = this._data?.vehicleConfigs || [];
    const entries = Object.entries(settings);
    const rows = entries.length ? entries.map(([vehicleId, vehicle]) => {
      const enabled = !!vehicle.enabled;
      const loadpoint = this._loadpoints().find((lp) => lp.loadpoint_id === vehicleId);
      const sharedVehicle = vehicleId === 'generic_ev' && this._data?.sharedCharger?.enabled;
      const name = sharedVehicle ? (vehicle.display_name || 'Shared charger') : loadpoint
        ? this._loadpointLabel(loadpoint)
        : evCarName(vehicle.display_name || vehicleId);
      const next = this._nextDeparture(vehicle);
      const chargeFrom = EV_CHARGE_FROM.find(([key]) => key === vehicle.charge_from)?.[1];
      const floor = Number(vehicle.home_battery_floor) > 0 ? `${vehicle.home_battery_floor}%` : 'its backup reserve';
      const summary = [
        `Target ${vehicle.target_soc ?? '--'}%`,
        next ? `Next departure ${EV_WEEKDAYS[Number(next.day)][1]} ${next.time}` : 'No departure set',
        vehicle.charge_from === 'solar_battery' ? `${chargeFrom} (above ${floor})` : chargeFrom,
        evSmartUsesGrid(vehicle.charge_from, vehicle.grid_after_floor) ? `Grid up to ${this._priceText(vehicle.max_grid_price_cents)}` : '',
      ].filter(Boolean).join(' | ');
      const config = vehicleConfigs.find((item) => item.vehicle_id === vehicleId) || {};
      const effectiveCapacity = sharedVehicle ? vehicle.effective_battery_capacity_kwh
        : (config.effective_battery_capacity_kwh ?? vehicle.effective_battery_capacity_kwh);
      const capacitySource = config.battery_capacity_source || vehicle.battery_capacity_source || 'default_estimate';
      const manualCapacity = config.battery_capacity_kwh ?? config.charger_fallback_battery_capacity_kwh ?? '';
      const sourceLabel = {
        manual: 'set by you', provider: 'from your car', model_estimate: 'estimated from your car model',
        default_estimate: 'default, enter yours below',
      }[capacitySource] || this._title(capacitySource);
      return `
        <div class="smart-row">
          <div class="smart-details">
            <div class="smart-name">${this._escHtml(name)}</div>
            <div class="smart-meta">${this._escHtml(summary)}</div>
            <div class="smart-meta">Usable capacity ${this._escHtml(effectiveCapacity ?? 60)} kWh | ${this._escHtml(sharedVehicle ? 'Selected vehicle' : sourceLabel)}</div>
          </div>
          <button class="command smart-toggle" data-smart-toggle="${this._escAttr(vehicleId)}" data-enabled="${enabled ? 'false' : 'true'}" aria-pressed="${enabled ? 'true' : 'false'}" aria-label="Smart Schedule for ${this._escAttr(name)}: ${enabled ? 'on. Turn off' : 'off. Turn on'}" ${this._savingKey ? 'disabled' : ''}>
            <ha-icon icon="${enabled ? 'mdi:toggle-switch' : 'mdi:toggle-switch-off-outline'}"></ha-icon><span>Smart Schedule ${enabled ? 'On' : 'Off'}</span>
          </button>
          ${this._smartEditorHtml(vehicleId, vehicle, name)}
          ${sharedVehicle ? '' : `<div class="capacity-editor">
            <label>Capacity override (kWh)
              <input type="number" min="1" max="250" step="any" inputmode="decimal" data-capacity-input="${this._escAttr(vehicleId)}" value="${this._escAttr(manualCapacity)}" placeholder="Automatic">
            </label>
            <button class="command" data-capacity-save="${this._escAttr(vehicleId)}" ${this._savingKey ? 'disabled' : ''}>Save</button>
            <button class="command" data-capacity-clear="${this._escAttr(vehicleId)}" ${this._savingKey || manualCapacity === '' ? 'disabled' : ''}>Clear</button>
          </div>`}
        </div>
      `;
    }).join('') : '<div class="notice">No smart schedule vehicles configured.</div>';

    const anyEnabled = entries.some(([, vehicle]) => !!vehicle.enabled);
    return `
      <div class="mode-card wide">
        <div class="mode-head">
          <ha-icon icon="mdi:calendar-star"></ha-icon>
          <div class="mode-title">Smart Schedule</div>
          <div class="pill ${anyEnabled ? 'on' : ''}">${anyEnabled ? 'On' : 'Off'}</div>
        </div>
        <div class="smart-list">${rows}</div>
      </div>
    `;
  }

  // One Save writes every edited setting. The battery and grid parts are
  // shown only for the Charge from choices that use them.
  _smartEditorHtml(vehicleId, vehicle, name) {
    const vid = this._escAttr(vehicleId);
    const chargeFrom = EV_CHARGE_FROM.some(([key]) => key === vehicle.charge_from) ? vehicle.charge_from : 'cheapest';
    const notice = this._notice?.smartVehicle === vehicleId ? this._notice : null;
    const id = key => `smart-${vehicleId}-${key}`.replace(/[^A-Za-z0-9_-]/g, '_');
    const attrs = (field, day) => `id="${this._escAttr(id(day == null ? field : `${field}-${day}`))}" data-smart-input="${vid}" data-smart-field="${field}"${day == null ? '' : ` data-departure-day="${day}"`}`;
    const label = (field, text) => `<label for="${this._escAttr(id(field))}">${this._escHtml(text)}</label>`;
    const check = (field, text) => `<div class="field check"><input type="checkbox" ${attrs(field)} ${vehicle[field] ? 'checked' : ''}>${label(field, text)}</div>`;
    const number = (field, text, unit, bounds) => `
      <div class="field">${label(field, `${text} (${unit})`)}
        <div class="unit-input"><input type="number" ${bounds} ${attrs(field)} value="${this._escAttr(vehicle[field] ?? '')}"><span class="unit" aria-hidden="true">${this._escHtml(unit)}</span></div>
      </div>`;
    const times = vehicle.departure_times || {};
    const advice = this._data?.autoStatus?.states?.[vehicleId]?.setting_suggestions;
    let learned = '';
    if (vehicle.auto_apply_suggestions) {
      if (advice?.status === 'ready') {
        const days = advice.history_days ? ` from ${advice.history_days} days of trips` : '';
        const plugIn = advice.typical_plug_in_soc != null ? `; usually plugs in around ${Math.round(advice.typical_plug_in_soc)}%` : '';
        learned = `Learning departure times and target${days}${plugIn}.`;
      } else {
        learned = 'Learning this car\'s routine. Your saved times and target apply until there are a few trips to learn from.';
      }
    }
    return `
      <div class="smart-editor" data-smart-form="${vid}">
        <div class="smart-pair">
          <div class="field">${label('charge_from', 'Charge from')}
            <select ${attrs('charge_from')} aria-describedby="${this._escAttr(id('charge_from-help'))}">
              ${EV_CHARGE_FROM.map(([key, text]) => `<option value="${key}" ${key === chargeFrom ? 'selected' : ''}>${this._escHtml(text)}</option>`).join('')}
            </select>
            <div class="field-help" id="${this._escAttr(id('charge_from-help'))}" data-charge-from-help>${this._escHtml(EV_CHARGE_FROM.find(([key]) => key === chargeFrom)[2])}</div>
          </div>
        </div>
        <div class="smart-part" data-smart-part="battery" ${chargeFrom === 'solar_battery' ? '' : 'hidden'}>
          <div class="smart-pair">
            ${number('home_battery_floor', 'Keep home battery above', '%', 'min="0" max="100" step="1"')}
            ${check('grid_after_floor', 'Use grid after the floor to be ready by departure')}
          </div>
          <div class="field-help">0% keeps it above its backup reserve.</div>
        </div>
        <div class="smart-pair">${number('target_soc', 'Target', '%', 'min="1" max="100" step="1"')}</div>
        <div class="departure-editor">
          <div class="departure-title">Departure times (HA local time)</div>
          <div class="departure-grid">
            ${EV_WEEKDAYS.map(([day, short, long]) => `
              <label>${short}
                <input type="time" ${attrs('departure_times', day)} aria-label="${long} departure" value="${this._escAttr(times[day] || '')}">
              </label>`).join('')}
          </div>
          <div class="field-help">Clear a day to have no departure that day.</div>
        </div>
        <div class="smart-part" data-smart-part="grid" ${evSmartUsesGrid(chargeFrom, vehicle.grid_after_floor) ? '' : 'hidden'}>
          <div class="smart-pair">
            ${number('max_grid_price_cents', 'Maximum grid price', this._priceUnit(), 'step="any"')}
            ${check('must_reach_by_departure', 'Must reach target by departure (may buy grid above the limit)')}
          </div>
          <div class="field-help">The highest grid import price Smart Schedule pays. 0 allows only free or negative prices.</div>
        </div>
        <div class="smart-part">
          ${check('auto_apply_suggestions', 'Learn departure times and target from my trips')}
          <div class="field-help">Updates the target and departure times daily.${learned ? ` ${this._escHtml(learned)}` : ''}</div>
        </div>
        ${notice ? `<div class="notice ${this._escAttr(notice.type)}" role="${notice.type === 'error' || notice.type === 'warn' ? 'alert' : 'status'}" aria-atomic="true" data-smart-feedback>${this._escHtml(notice.message)}</div>` : ''}
        <div class="smart-actions">
          ${notice?.conflicts?.length ? '<button class="command" data-smart-discard>Discard conflicting edits and refresh</button>' : ''}
          <button class="command primary" data-smart-save="${vid}" data-vehicle-name="${this._escAttr(name)}" ${this._savingKey ? 'disabled' : ''}><ha-icon icon="mdi:content-save"></ha-icon><span>Save Smart Schedule for ${this._escHtml(name)}</span></button>
        </div>
      </div>`;
  }

  // Follow unsaved choices: help text and which parts apply.
  _syncSmartForm(form) {
    const input = field => form.querySelector(`[data-smart-field="${field}"]`);
    const chargeFrom = input('charge_from')?.value;
    const help = form.querySelector('[data-charge-from-help]');
    if (help) help.textContent = EV_CHARGE_FROM.find(([key]) => key === chargeFrom)?.[2] || '';
    const battery = form.querySelector('[data-smart-part="battery"]');
    if (battery) battery.hidden = chargeFrom !== 'solar_battery';
    const grid = form.querySelector('[data-smart-part="grid"]');
    if (grid) grid.hidden = !evSmartUsesGrid(chargeFrom, input('grid_after_floor')?.checked === true);
  }

  _haClock() {
    const options = { weekday: 'short', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' };
    let parts;
    try {
      parts = new Intl.DateTimeFormat('en-US', { ...options, timeZone: this._hass?.config?.time_zone || undefined }).formatToParts(new Date());
    } catch (_err) {
      parts = new Intl.DateTimeFormat('en-US', options).formatToParts(new Date());
    }
    const part = type => parts.find(item => item.type === type)?.value;
    const day = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'].indexOf(part('weekday'));
    return { day: Math.max(0, day), minutes: (Number(part('hour')) % 24) * 60 + Number(part('minute')) };
  }

  // The next departure in HA local time: later today, else the next day with
  // a time (up to the same weekday next week). Null without departures.
  _nextDeparture(vehicle) {
    const clock = this._haClock();
    const times = vehicle?.departure_times || {};
    for (let offset = 0; offset <= 7; offset += 1) {
      const day = (clock.day + offset) % 7;
      const time = times[String(day)];
      if (!/^\d{2}:\d{2}$/.test(time || '')) continue;
      const [hour, minute] = time.split(':').map(Number);
      if (offset === 0 && hour * 60 + minute <= clock.minutes) continue;
      return { day: String(day), time };
    }
    return null;
  }

  async _saveSmartSchedule(vehicleId, source = this._smartSettings(vehicleId), name = vehicleId) {
    const inputs = [...this.shadowRoot.querySelectorAll(`[data-smart-input="${CSS.escape(vehicleId)}"]`)];
    const entries = inputs.map(input => [input, this._settingDrafts.get(input._evFieldKey)]).filter(([, draft]) => draft);
    if (!entries.length) {
      this._notice = { type: '', smartVehicle: vehicleId, message: `No unsaved Smart Schedule changes for ${name}.` };
      this._scheduleRender();
      return false;
    }
    if (!source) return this._settingError('The vehicle schedule is unavailable. Refresh and try again.', undefined, vehicleId);
    // Guard each edit against the value shown when that field was first edited.
    const opened = { ...source };
    for (const [input, draft] of entries) {
      const { smartField: field, departureDay: day } = input.dataset;
      if (day == null) {
        opened[field] = draft.opened?.[field];
        continue;
      }
      if (opened.departure_times === source.departure_times) opened.departure_times = { ...source.departure_times };
      if (Object.hasOwn(draft.opened?.departure_times || {}, day)) opened.departure_times[day] = draft.opened.departure_times[day];
      else delete opened.departure_times[day];
    }
    const edited = field => entries.find(([input]) => input.dataset.smartField === field)?.[0];
    const chargeFrom = edited('charge_from')?.value ?? opened.charge_from;
    const gridAfterFloor = edited('grid_after_floor')?.checked ?? opened.grid_after_floor;
    // Edits to parts the chosen Charge from hides are not sent; Save discards them.
    const applies = field => {
      if (field === 'home_battery_floor' || field === 'grid_after_floor') return chargeFrom === 'solar_battery';
      if (field === 'max_grid_price_cents' || field === 'must_reach_by_departure') return evSmartUsesGrid(chargeFrom, gridAfterFloor);
      return true;
    };
    const value = (input, field) => {
      if (input.type === 'checkbox') return input.checked;
      if (field === 'charge_from') {
        if (!EV_CHARGE_FROM.some(([key]) => key === input.value)) throw new Error('Choose where the car charges from.');
        return input.value;
      }
      const raw = String(input.value ?? '').trim();
      const number = Number(raw);
      if (!raw || input.validity?.badInput || !Number.isFinite(number)) throw new Error(`Enter a valid number for ${EV_SMART_FIELDS[field]}.`);
      const min = { target_soc: 1, home_battery_floor: 0 }[field];
      if (min != null && (!Number.isInteger(number) || number < min || number > 100)) {
        throw new Error(`${EV_SMART_FIELDS[field]} must be a whole percentage from ${min} to 100.`);
      }
      return number;
    };
    const changes = {};
    try {
      for (const [input] of entries) {
        const { smartField: field, departureDay: day } = input.dataset;
        if (!applies(field)) continue;
        if (day == null) {
          changes[field] = value(input, field);
          continue;
        }
        if (input.validity?.badInput || (input.value && !/^([01]\d|2[0-3]):[0-5]\d$/.test(input.value))) {
          throw new Error(`Enter a valid departure time for ${EV_WEEKDAYS[Number(day)][2]}.`);
        }
        changes.departure_times = changes.departure_times || { ...opened.departure_times };
        if (input.value) changes.departure_times[day] = input.value;
        else delete changes.departure_times[day];
      }
    } catch (err) {
      return this._settingError(err.message, undefined, vehicleId);
    }
    const labels = Object.keys(changes).map(field => EV_SMART_FIELDS[field]).join(', ');
    return this._writeSmartSettings(vehicleId, opened, changes, {
      message: labels
        ? `Saved for ${name} and confirmed by Home Assistant: ${labels}. Applies from the next charging decision.`
        : `Nothing to save for ${name}: the edited settings do not apply to this Charge from choice.`,
      smartVehicle: vehicleId,
      drafts: entries.map(([input, draft]) => [input._evFieldKey, draft]),
    });
  }

  _pruneStaleProfileDrafts() {
    let pruned = false;
    for (const [key, draft] of [...this._settingDrafts]) {
      let scope;
      try { scope = JSON.parse(draft.scope); } catch (_err) { continue; }
      if (!Array.isArray(scope) || scope[0] !== 'smart') continue;
      const current = this._smartSettings(scope[1]);
      if (!current) continue;
      if ((current.shared_charger_profile_id ?? null) !== scope[2]) {
        this._settingDrafts.delete(key);
        pruned = true;
      }
    }
    if (pruned && !this._savingKey) {
      this._notice = { type: 'warn', message: 'A different car was selected on the shared charger. Unsaved Smart Schedule edits for the previous car were discarded so they cannot apply to the wrong car. Review the selected car.' };
    }
    return pruned;
  }

  _attachEvents() {
    const sharedAtRender = this._data?.sharedCharger;
    this.shadowRoot.querySelectorAll('[data-ev-return]').forEach((button) => {
      button.addEventListener('click', () => this._setEvReturn(
        button.dataset.evReturnEntry, button.dataset.evReturnVehicle, button.dataset.evReturn));
    });
    this.shadowRoot.querySelectorAll('[data-return-threshold]').forEach((input) => {
      const vehicleId = input.dataset.returnThreshold;
      const label = this.shadowRoot.querySelector(`[data-return-threshold-label="${CSS.escape(vehicleId)}"]`);
      input.addEventListener('input', () => { if (label) label.textContent = evReturnThresholdLabel(evReturnThreshold(input.value)); });
      input.addEventListener('change', () => this._runCommand(
        `return-threshold:${vehicleId}`, EV_PANEL_PATHS.vehicleConfig,
        { vehicle_id: vehicleId, return_prompt_threshold: evReturnThreshold(input.value) },
        'Notification threshold saved'));
    });
    const discardConflicts = () => {
      for (const [key, failed] of this._notice?.conflicts || []) {
        if (this._settingDrafts.get(key) === failed) this._settingDrafts.delete(key);
      }
      this._refresh();
    };
    this.shadowRoot.querySelector('[data-discard-conflict]')?.addEventListener('click', discardConflicts);
    this.shadowRoot.querySelector('[data-smart-discard]')?.addEventListener('click', discardConflicts);
    this.shadowRoot.querySelector('[data-connected-vehicle]')?.addEventListener('change', (event) => {
      this._runCommand('shared:select', EV_PANEL_PATHS.sharedCharger,
        { operation: 'select', vehicle_id: event.target.value || null }, 'Connected vehicle selected', sharedAtRender);
    });
    this.shadowRoot.querySelectorAll('[data-shared-save]').forEach((button) => {
      button.addEventListener('click', () => this._saveSharedVehicle(button.dataset.sharedSave === 'new', sharedAtRender));
    });
    this.shadowRoot.querySelector('[data-shared-circuit-toggle]')?.addEventListener('change', (event) => {
      this._saveSharedCircuit({ shared_circuit_enabled: event.target.checked });
    });
    const circuitLimit = this.shadowRoot.querySelector('[data-shared-circuit-limit]');
    const circuitSave = this.shadowRoot.querySelector('[data-shared-circuit-save]');
    const circuitLimitValue = () => {
      const limit = Number(circuitLimit?.value);
      return Number.isInteger(limit) && limit >= SHARED_CIRCUIT_MIN_AMPS && limit <= SHARED_CIRCUIT_MAX_AMPS ? limit : null;
    };
    // Update in place while typing so a re-render never steals focus.
    circuitLimit?.addEventListener('input', () => {
      this._sharedCircuitDraft = circuitLimit.value;
      const limit = circuitLimitValue();
      circuitLimit.setAttribute('aria-invalid', limit === null ? 'true' : 'false');
      const help = this.shadowRoot.getElementById('shared-circuit-limit-help');
      if (help) help.textContent = limit === null
        ? `Enter a whole number from ${SHARED_CIRCUIT_MIN_AMPS} to ${SHARED_CIRCUIT_MAX_AMPS} A.`
        : 'Breaker or load-sharing limit, whichever is lower.';
      if (circuitSave) circuitSave.disabled = !!this._savingKey || limit === null || limit === this._data?.sharedCircuit?.limit;
    });
    const saveCircuitLimit = () => {
      const limit = circuitLimitValue();
      if (limit !== null && limit !== this._data?.sharedCircuit?.limit) this._saveSharedCircuit({ shared_circuit_limit_amps: limit });
    };
    circuitSave?.addEventListener('click', saveCircuitLimit);
    circuitLimit?.addEventListener('keydown', (event) => { if (event.key === 'Enter') saveCircuitLimit(); });
    this.shadowRoot.querySelectorAll('[data-suggestion-accept]').forEach((button) => {
      button.addEventListener('click', () => {
        const vehicleId = button.dataset.suggestionAccept;
        this._runCommand(`suggestions:${vehicleId}`, EV_PANEL_PATHS.autoSuggestions,
          { vehicle_id: vehicleId, accept: 'all' }, 'Suggested Smart Schedule settings applied');
      });
    });
    this.shadowRoot.querySelectorAll('[data-suggestion-option]').forEach((button) => {
      button.addEventListener('click', () => {
        let option = null;
        try { option = JSON.parse(button.dataset.option || 'null'); } catch (_err) { option = null; }
        if (!option) return;
        const vehicleId = button.dataset.suggestionOption;
        this._runCommand(`suggestions:${vehicleId}`, EV_PANEL_PATHS.autoSuggestions,
          { vehicle_id: vehicleId, option }, 'Smart Schedule setting updated');
      });
    });
    this.shadowRoot.querySelector('[data-shared-delete]')?.addEventListener('click', (event) => {
      this._runCommand('shared:delete', EV_PANEL_PATHS.sharedCharger,
        { operation: 'delete', vehicle_id: event.currentTarget.dataset.sharedDelete }, 'Vehicle removed', sharedAtRender);
    });
    this.shadowRoot.querySelector('[data-action="refresh"]')?.addEventListener('click', () => this._refresh());
    this.shadowRoot.querySelector('[data-action="toggle-modes"]')?.addEventListener('click', () => this._toggleModes());
    this.shadowRoot.querySelector('[data-control="loadpoint"]')?.addEventListener('change', (event) => {
      this._selectedLoadpointId = event.target.value;
      this._scheduleRender();
    });
    this.shadowRoot.querySelector('[data-control="duration"]')?.addEventListener('change', (event) => {
      this._durationMinutes = Number(event.target.value) || 60;
      this._scheduleRender();
    });
    this.shadowRoot.querySelectorAll('[data-policy]').forEach((button) => {
      button.addEventListener('click', () => {
        this._policy = button.dataset.policy;
        this._scheduleRender();
      });
    });
    this.shadowRoot.querySelector('[data-control="keep-battery"]')?.addEventListener('change', (event) => {
      this._preserveHomeBattery = Boolean(event.target.checked);
      this._scheduleRender();
    });
    this.shadowRoot.querySelector('[data-action="configure-solar"]')?.addEventListener('click', event => this._openSolarSettings(event.currentTarget));
    this.shadowRoot.querySelector('[data-action="start"]')?.addEventListener('click', () => this._startPolicy());
    this.shadowRoot.querySelector('[data-action="stop"]')?.addEventListener('click', () => this._stopLoadpoint());
    this.shadowRoot.querySelector('[data-action="boost"]')?.addEventListener('click', () => this._boostLoadpoint());
    this.shadowRoot.querySelectorAll('[data-save-mode]').forEach((button) => {
      button.addEventListener('click', () => this._saveMode(button.dataset.saveMode));
    });
    this.shadowRoot.querySelectorAll('[data-smart-toggle]').forEach((button) => {
      const opened = this._smartSettings(button.dataset.smartToggle);
      button.addEventListener('click', () => this._toggleSmartSchedule(button.dataset.smartToggle, button.dataset.enabled === 'true', opened));
    });
    this.shadowRoot.querySelectorAll('[data-capacity-save]').forEach((button) => {
      const opened = this._data?.vehicleConfigs?.find(item => item.vehicle_id === button.dataset.capacitySave);
      button.addEventListener('click', () => this._saveVehicleCapacity(button.dataset.capacitySave, false, opened));
    });
    this.shadowRoot.querySelectorAll('[data-capacity-clear]').forEach((button) => {
      const opened = this._data?.vehicleConfigs?.find(item => item.vehicle_id === button.dataset.capacityClear);
      button.addEventListener('click', () => this._saveVehicleCapacity(button.dataset.capacityClear, true, opened));
    });
    this.shadowRoot.querySelectorAll('details[data-car]').forEach((details) => {
      details.addEventListener('toggle', () => {
        if (details.open) this._openCars.add(details.dataset.car);
        else this._openCars.delete(details.dataset.car);
      });
    });
    const carsAtRender = this._carRows();
    this.shadowRoot.querySelectorAll('[data-car-save]').forEach((button) => {
      const row = carsAtRender.find(item => item.id === button.dataset.carSave);
      button.addEventListener('click', () => this._saveCar(button.dataset.carSave, row));
    });
    this.shadowRoot.querySelectorAll('[data-smart-form]').forEach((form) => {
      const sync = () => this._syncSmartForm(form);
      form.querySelectorAll('[data-smart-field="charge_from"], [data-smart-field="grid_after_floor"]')
        .forEach(input => input.addEventListener('change', sync));
      sync();
    });
    this.shadowRoot.querySelectorAll('[data-smart-save]').forEach((button) => {
      const vehicleId = button.dataset.smartSave;
      const opened = this._smartSettings(vehicleId);
      const name = button.dataset.vehicleName || vehicleId;
      button.addEventListener('click', () => this._saveSmartSchedule(vehicleId, opened, name));
    });
  }

  refresh() { this._refresh(); }

  _refresh() {
    if (this._savingKey) return;
    this._notice = null;
    this._lastFetch = 0;
    this._lastRequestStartedAt = 0;
    this._maybeLoadData(true);
  }

  _toggleModes() {
    this._modesExpanded = !this._modesExpanded;
    const toggle = this.shadowRoot.querySelector('[data-action="toggle-modes"]');
    const grid = this.shadowRoot.querySelector('#ev-mode-grid');
    toggle?.setAttribute('aria-expanded', this._modesExpanded ? 'true' : 'false');
    toggle?.setAttribute('title', `${this._modesExpanded ? 'Collapse' : 'Expand'} EV charging modes`);
    toggle?.querySelector('ha-icon')?.setAttribute('icon', `mdi:chevron-${this._modesExpanded ? 'up' : 'down'}`);
    if (grid) grid.hidden = !this._modesExpanded;
    this._lastRenderSignature = this._renderSignature();
    this.dispatchEvent(new CustomEvent('power-sync-card-resize', { bubbles: true, composed: true }));
  }

  async _startPolicy() {
    const loadpoint = this._selectedLoadpoint();
    if (!loadpoint) return;
    await this._runCommand(
      'command:start',
      this._commandPath(loadpoint.loadpoint_id),
      {
        command: 'start_policy_charging',
        policy: this._policy,
        duration_minutes: this._durationMinutes,
        ...(this._policy !== 'solar_only' && this._preserveHomeBattery
          ? { preserve_home_battery: true }
          : {}),
      },
      'Start request accepted',
    );
  }

  async _stopLoadpoint() {
    const loadpoint = this._selectedLoadpoint();
    if (!loadpoint) return;
    await this._runCommand(
      'command:stop',
      this._commandPath(loadpoint.loadpoint_id),
      { command: 'stop_charging' },
      'Stop request accepted',
    );
  }

  async _boostLoadpoint() {
    const loadpoint = this._selectedLoadpoint();
    if (!loadpoint) return;
    await this._runCommand(
      'command:boost',
      EV_PANEL_PATHS.boost,
      {
        vehicle_id: loadpoint.loadpoint_id,
        duration_minutes: this._durationMinutes,
      },
      'Boost request accepted',
    );
  }

  _modeSettings(kind) {
    return this._data?.[{ solar: 'solarConfig', price: 'priceSettings', scheduled: 'scheduledSettings' }[kind]];
  }

  _smartSettings(vehicleId) {
    return (this._data?.autoSettings ?? this._data?.autoStatus?.settings)?.[vehicleId];
  }

  _fieldContext(input) {
    const d = input.dataset;
    if (d.setting) {
      const [kind, field] = d.setting.split(':');
      return { scope: kind, field, opened: this._modeSettings(kind) };
    }
    if (d.smartInput) {
      const opened = this._smartSettings(d.smartInput);
      return { scope: JSON.stringify(['smart', d.smartInput, opened?.shared_charger_profile_id ?? null]),
        field: d.departureDay == null ? d.smartField : `${d.smartField}:${d.departureDay}`, opened };
    }
    if (d.capacityInput) {
      return { scope: 'capacity:' + d.capacityInput, field: 'battery_capacity_kwh',
        opened: this._data?.vehicleConfigs?.find(item => item.vehicle_id === d.capacityInput) };
    }
    if (d.carInput) {
      return { scope: 'car:' + d.carInput, field: d.carField,
        opened: this._carRows().find(row => row.id === d.carInput)?.values };
    }
    const sharedKey = ['sharedName', 'sharedSoc', 'sharedCapacity'].find(key => key in d);
    if (sharedKey) {
      const opened = this._data?.sharedCharger;
      return { scope: 'shared:' + (opened?.selected_vehicle_id || ''), field: sharedKey, opened };
    }
    return null;
  }

  _bindSettingDrafts(focus) {
    const inputs = this.shadowRoot.querySelectorAll('[data-setting], [data-smart-input], [data-capacity-input], [data-car-input], [data-shared-name], [data-shared-soc], [data-shared-capacity]');
    for (const input of inputs) {
      const context = this._fieldContext(input);
      const key = JSON.stringify([context.scope, context.field]);
      input._evFieldKey = key;
      const read = () => input.type === 'checkbox' ? input.checked : input.value;
      const initial = read();
      const draft = this._settingDrafts.get(key);
      if (draft) {
        if (input.type === 'checkbox') input.checked = draft.value;
        else input.value = draft.value;
        const details = input.closest('details');
        if (details) details.open = true;
      }
      const record = () => {
        const old = this._settingDrafts.get(key);
        const value = read();
        if (value === initial && !input.validity?.badInput) this._settingDrafts.delete(key);
        else this._settingDrafts.set(key, { ...context, opened: old?.opened ?? context.opened, value, invalid: !!input.validity?.badInput });
      };
      input.addEventListener('input', record);
      input.addEventListener('change', record);
      if (focus?.key === key) {
        input.focus({ preventScroll: true });
        if (focus.start != null) input.setSelectionRange?.(focus.start, focus.end);
      }
    }
  }

  _settingError(message, conflicts, smartVehicle) {
    this._notice = { type: 'error', message, conflicts, smartVehicle };
    this._scheduleRender();
    return false;
  }

  async _settingsWrite(savingKey, message, write, drafts = [], smartVehicle) {
    if (this._savingKey) return false;
    if (typeof this._hass?.callApi !== 'function') return this._settingError('Home Assistant is unavailable.', undefined, smartVehicle);
    this._savingKey = savingKey;
    this._notice = { type: '', message: 'Checking and saving settings…', smartVehicle };
    this._scheduleRender();
    const hass = this._hass;
    const request = async (method, path, payload) => {
      let result;
      try {
        result = await hass.callApi(method, path, payload);
      } catch (err) {
        if (!err?.body?.error) throw err;
        result = err.body;
      }
      if (result?.success !== true) {
        const error = new Error(result?.error || 'Home Assistant did not confirm the request.');
        error.code = result?.code;
        error.field = result?.field;
        throw error;
      }
      return result;
    };
    try {
      const confirmed = await write(request);
      for (const [key, sent] of drafts) {
        const draft = this._settingDrafts.get(key);
        if (draft === sent) this._settingDrafts.delete(key);
        else if (draft && confirmed) this._settingDrafts.set(key, { ...draft, opened: confirmed });
      }
      this._notice = { type: '', message, smartVehicle };
      EV_PANEL_CACHE.delete(this._cacheKey());
      await this._loadData(this._cacheKey());
      return true;
    } catch (err) {
      if (err?.code === 'shared_profile_changed') {
        // Never keep an edit that was opened for a different car on this
        // shared charger: discard it, explain, then reload the selected car.
        const scopes = new Set(drafts.map(([, draft]) => draft.scope));
        for (const [key, draft] of [...this._settingDrafts]) {
          if (scopes.has(draft.scope)) this._settingDrafts.delete(key);
        }
        this._notice = { type: 'warn', smartVehicle, message: 'Not saved: a different car was selected on the shared charger before this change reached Home Assistant. The unsaved edit was discarded so it cannot apply to the wrong car, and settings were refreshed. Review the selected car and try again.' };
        EV_PANEL_CACHE.delete(this._cacheKey());
        await this._loadData(this._cacheKey());
        return false;
      }
      const field = err?.field;
      const matches = draft => draft.field === field || String(draft.field).startsWith(field + ':');
      return this._settingError(err?.message || err?.body?.message || 'Could not confirm the saved settings.',
        err?.code === 'settings_conflict' ? drafts.filter(([, draft]) => matches(draft)) : undefined, smartVehicle);
    } finally {
      this._savingKey = null;
      this._scheduleRender();
    }
  }

  _requirePatch(record, patch) {
    if (!record || !Object.entries(patch).every(([key, value]) => this._equalSetting(record[key], value))) {
      throw new Error('Home Assistant did not return the requested settings. Refresh and check the saved values.');
    }
  }

  _equalSetting(a, b) {
    if (a === b) return true;
    if (!a || !b || typeof a !== 'object' || typeof b !== 'object') return false;
    return Object.keys(a).length === Object.keys(b).length &&
      Object.keys(a).every(key => Object.hasOwn(b, key) && this._equalSetting(a[key], b[key]));
  }

  _checkSetting(opened, current, desired, field) {
    if (!this._equalSetting(current, opened) && !this._equalSetting(current, desired)) {
      const error = new Error('This setting changed while you were editing. Review its saved value.');
      error.code = 'settings_conflict';
      error.field = field;
      throw error;
    }
  }

  _modeValue(input, key) {
    if (input.type === 'checkbox') return input.checked;
    if (input.type === 'number') {
      const raw = input.value.trim();
      const value = Number(raw);
      const whole = input.step === '1';
      if (!raw || input.validity?.badInput || !Number.isFinite(value) || (whole && !Number.isSafeInteger(value)) ||
          (input.min !== '' && input.min != null && value < Number(input.min)) ||
          (input.max !== '' && input.max != null && value > Number(input.max))) {
        throw new Error('Enter a valid ' + (whole ? 'whole number' : 'number') + ' for ' + (input.dataset.label || key.replaceAll('_', ' ')) + (input.min !== '' && input.min != null && input.max !== '' && input.max != null ? ` (${input.min} to ${input.max})` : '') + '.');
      }
      return value;
    }
    if (input.type === 'time' && !/^([01]\d|2[0-3]):[0-5]\d$/.test(input.value)) throw new Error('Enter a valid local time.');
    return input.value;
  }

  _collectModePayload(kind) {
    const patch = {};
    for (const input of this.shadowRoot.querySelectorAll(`[data-setting^="${kind}:"]`)) {
      if (!this._settingDrafts.has(input._evFieldKey)) continue;
      const key = input.dataset.setting.split(':')[1];
      patch[key] = this._modeValue(input, key);
    }
    return patch;
  }

  async _saveMode(kind) {
    const path = { solar: EV_PANEL_PATHS.solar, price: EV_PANEL_PATHS.price, scheduled: EV_PANEL_PATHS.scheduled }[kind];
    if (!path) return false;
    const drafts = [...this._settingDrafts].filter(([, item]) => item.scope === kind);
    if (!drafts.length) return false;
    const member = kind === 'solar' ? 'config' : 'settings';
    const title = { solar: 'Solar Surplus', price: 'Price Level', scheduled: 'Scheduled Charging' }[kind];
    const labels = drafts.map(([, item]) => this.shadowRoot.querySelector(`[data-setting="${CSS.escape(kind + ':' + item.field)}"]`)?.dataset.label || item.field);
    const message = `${title} saved and confirmed by Home Assistant: ${labels.join(', ')}.`;
    return this._settingsWrite('mode:' + kind, message, async request => {
      const patch = this._collectModePayload(kind);
      const latest = (await request('GET', path))[member];
      const effective = { ...latest, ...patch };
      if (effective.preserve_home_battery === true && effective.no_grid_import === true) {
        throw new Error('Choose either Keep home battery for the house or Limit grid import, not both.');
      }
      for (const [, draft] of drafts) {
        if (!Object.hasOwn(latest || {}, draft.field) || !Object.hasOwn(draft.opened || {}, draft.field)) {
          throw new Error('These settings are unavailable. Refresh before editing.');
        }
        this._checkSetting(draft.opened[draft.field], latest[draft.field], patch[draft.field], draft.field);
      }
      this._requirePatch((await request('POST', path, patch))[member], patch);
      const confirmed = (await request('GET', path))[member];
      this._requirePatch(confirmed, patch);
      return confirmed;
    }, drafts);
  }

  // Only canonical settings are written; a departure_times value is one day's time.
  _validSmartValue(key, value) {
    switch (key) {
      case 'departure_times': return typeof value === 'string' && /^([01]\d|2[0-3]):[0-5]\d$/.test(value);
      case 'charge_from': return EV_CHARGE_FROM.some(([choice]) => choice === value);
      case 'max_grid_price_cents': return Number.isFinite(value);
      case 'target_soc': return Number.isInteger(value) && value >= 1 && value <= 100;
      case 'home_battery_floor': return Number.isInteger(value) && value >= 0 && value <= 100;
      case 'enabled': case 'grid_after_floor': case 'must_reach_by_departure': case 'auto_apply_suggestions':
        return typeof value === 'boolean';
      default: return false;
    }
  }

  async _writeSmartSettings(vehicleId, opened, changes, options = {}) {
    const { toggle = false, message = 'Smart Schedule settings saved', drafts = [] } = options;
    return this._settingsWrite('smart:' + vehicleId, message, async request => {
      const path = EV_PANEL_PATHS.autoSettings;
      const profile = opened?.shared_charger_profile_id;
      const shared = ['generic_ev', '_default', 'ev'].includes(vehicleId) && this._data?.sharedCharger?.enabled;
      const read = async () => {
        const current = (await request('GET', path)).settings?.[vehicleId];
        if (!opened || !current || (opened.vehicle_id != null && opened.vehicle_id !== vehicleId) || (current.vehicle_id != null && current.vehicle_id !== vehicleId) ||
            (current.shared_charger_profile_id ?? null) !== (profile ?? null) || (shared && !profile)) {
          const error = new Error('The selected vehicle profile changed or is unavailable. Reopen its settings.');
          error.code = 'shared_profile_changed';
          throw error;
        }
        return current;
      };
      const current = await read();
      if (toggle && (typeof changes.enabled !== 'boolean' || Object.keys(changes).length !== 1)) {
        throw new Error('A schedule toggle requires a single enabled setting.');
      }
      const patch = {};
      for (const [key, desired] of Object.entries(changes)) {
        if (!Object.hasOwn(opened, key) || !Object.hasOwn(current, key)) {
          throw new Error('This setting is unavailable on the installed integration.');
        }
        if (key === 'departure_times') {
          if (!desired || typeof desired !== 'object' || Array.isArray(desired)) throw new Error('Enter departure times.');
          const before = opened[key] || {};
          const merged = { ...current[key] };
          for (const day of new Set([...Object.keys(before), ...Object.keys(desired)])) {
            if (this._equalSetting(before[day], desired[day])) continue;
            if (!/^[0-6]$/.test(day) || (Object.hasOwn(desired, day) && !this._validSmartValue(key, desired[day]))) {
              throw new Error('Enter a valid departure time.');
            }
            this._checkSetting(before[day], current[key]?.[day], desired[day], `${key}:${day}`);
            if (Object.hasOwn(desired, day)) merged[day] = desired[day];
            else delete merged[day];
          }
          if (!this._equalSetting(current[key], merged)) patch[key] = merged;
        } else {
          if (!this._validSmartValue(key, desired)) throw new Error('Enter a valid value for ' + key.replaceAll('_', ' ') + '.');
          this._checkSetting(opened[key], current[key], desired, key);
          if (!this._equalSetting(current[key], desired)) patch[key] = desired;
        }
      }
      if (!Object.keys(patch).length) return current;
      const payload = { vehicle_id: vehicleId, ...patch };
      if (Object.hasOwn(opened, 'shared_charger_profile_id')) payload.shared_charger_profile_id = profile ?? null;
      const expected = Object.fromEntries(Object.keys(patch).map(key => [key, current[key]]));
      // HA replaces departure_times whole. Guard the complete map used for this merge.
      const guarded = current.settings_precondition_supported === true ? { ...payload, expected_settings: expected } : payload;
      const written = await request('POST', toggle ? EV_PANEL_PATHS.autoToggle : path, guarded);
      const ack = toggle ? written : written.settings;
      this._requirePatch(ack, payload);
      const confirmed = await read();
      this._requirePatch(confirmed, patch);
      return confirmed;
    }, drafts, options.smartVehicle);
  }

  async _toggleSmartSchedule(vehicleId, enabled, opened = this._smartSettings(vehicleId)) {
    return this._writeSmartSettings(vehicleId, opened, { enabled },
      { toggle: true, message: 'Smart Schedule updated' });
  }

  async _saveVehicleCapacity(vehicleId, clear, openedAtRender) {
    const input = this.shadowRoot.querySelector(`[data-capacity-input="${CSS.escape(vehicleId)}"]`);
    const draft = this._settingDrafts.get(input?._evFieldKey);
    const value = clear ? null : Number(input?.value || NaN);
    if (!clear && (!Number.isFinite(value) || value < 1 || value > 250)) return this._settingError('Capacity must be between 1 and 250 kWh.');
    const local = config => config?.battery_capacity_kwh ?? config?.charger_fallback_battery_capacity_kwh ?? null;
    const opened = draft?.opened ?? openedAtRender ?? this._data?.vehicleConfigs?.find(item => item.vehicle_id === vehicleId);
    const path = EV_PANEL_PATHS.vehicleConfig;
    return this._settingsWrite('capacity:' + vehicleId, clear ? 'Capacity override cleared' : 'Capacity updated', async request => {
      const read = async () => (await request('GET', path)).configs?.find(item => item.vehicle_id === vehicleId);
      // A discovered BYD/Geely has no stored profile until its first save;
      // the POST creates a provider-only profile, so treat it as empty.
      const provider = /^(byd|geely)_/i.test(vehicleId);
      const latest = (await read()) ?? (provider ? {} : undefined);
      const before = opened ?? (provider ? {} : undefined);
      if (!before || !latest) throw new Error('The vehicle capacity is unavailable.');
      this._checkSetting(local(before), local(latest), value, 'battery_capacity_kwh');
      const ack = (await request('POST', path, { vehicle_id: vehicleId, battery_capacity_kwh: value })).config;
      const confirmed = await read();
      for (const record of [ack, confirmed]) {
        if (record?.vehicle_id !== vehicleId || !Number.isFinite(record?.effective_battery_capacity_kwh) || local(record) !== value) {
          throw new Error('The vehicle capacity update could not be confirmed.');
        }
      }
      return confirmed;
    }, draft ? [[input._evFieldKey, draft]] : []);
  }

  async _writeShared(savingKey, payload, message, shared = this._data?.sharedCharger) {
    const scope = 'shared:' + (shared?.selected_vehicle_id || '');
    const drafts = payload.operation === 'save'
      ? [...this._settingDrafts].filter(([, draft]) => draft.scope === scope) : [];
    const opened = drafts[0]?.[1].opened ?? shared;
    return this._settingsWrite(savingKey, message, async request => {
      const path = EV_PANEL_PATHS.sharedCharger;
      const status = result => {
        const state = result.shared_charger;
        if (!state?.available || !Array.isArray(state.profiles)) throw new Error('Shared charger settings are unavailable.');
        return state;
      };
      const current = status(await request('GET', path));
      if (!opened || opened.selected_vehicle_id !== current.selected_vehicle_id) throw new Error('The connected vehicle changed. Reopen its settings.');
      if (!current.selection_allowed) throw new Error(current.selection_block_reason || 'The shared charger is busy.');
      const update = { ...payload };
      let id = payload.vehicle_id;
      const fields = ['name', 'soc_entity', 'battery_capacity_kwh'];
      const find = (state, lookup) => state.profiles.find(profile => profile.id === lookup);
      const match = profile => profile && fields.every(key => profile[key] === update[key]);
      if (id && !find(current, id)) throw new Error('The selected vehicle no longer exists.');
      if (payload.operation === 'save' && id) {
        const before = find(opened, id);
        if (!before) throw new Error('Reopen the selected vehicle.');
        const latest = find(current, id);
        for (const key of fields) {
          if (update[key] === before[key]) update[key] = latest[key];
          else this._checkSetting(before[key], latest[key], update[key], { name: 'sharedName', soc_entity: 'sharedSoc', battery_capacity_kwh: 'sharedCapacity' }[key]);
        }
      }
      const create = payload.operation === 'save' && !id;
      if (create) {
        const pending = this._pendingSharedCreate;
        if (pending && fields.every(key => pending.payload[key] === update[key])) {
          const matches = current.profiles.filter(profile => !pending.ids.includes(profile.id) && match(profile));
          if (matches.length === 1) { this._pendingSharedCreate = null; return current; }
          if (matches.length > 1) throw new Error('Multiple matching vehicles were found. Review the saved vehicles.');
        }
        this._pendingSharedCreate = { payload: update, ids: current.profiles.map(profile => profile.id) };
      }
      const ack = status(await request('POST', path, update));
      if (create) {
        const matches = ack.profiles.filter(profile => !find(current, profile.id) && match(profile));
        if (matches.length !== 1) throw new Error('Home Assistant did not confirm the new vehicle.');
        id = matches[0].id;
      }
      const verify = state => {
        const valid = payload.operation === 'save' ? match(find(state, id))
          : payload.operation === 'delete' ? !find(state, id)
          : state.selected_vehicle_id === id;
        if (!valid) throw new Error('The shared charger update could not be confirmed.');
      };
      verify(ack);
      const confirmed = status(await request('GET', path));
      verify(confirmed);
      if (create) this._pendingSharedCreate = null;
      return confirmed;
    }, drafts);
  }

  async _runCommand(savingKey, path, payload, successMessage, openedShared) {
    if (path === EV_PANEL_PATHS.sharedCharger) return this._writeShared(savingKey, payload, successMessage, openedShared);
    if (this._savingKey || !this._hass || typeof this._hass.callApi !== 'function') return;
    this._savingKey = savingKey;
    this._notice = null;
    this._error = null;
    this._scheduleRender();
    try {
      const response = await this._hass.callApi('POST', path, payload);
      if (response?.success !== true || response.data?.success === false) {
        throw new Error(response?.error || response?.data?.message || response?.message || 'Home Assistant did not confirm the command.');
      }
      this._notice = { type: '', message: successMessage };
      this._lastFetch = 0;
      this._lastRequestStartedAt = 0;
      EV_PANEL_CACHE.delete(this._cacheKey());
      await this._loadData(this._cacheKey());
    } catch (err) {
      this._notice = { type: 'error', message: err?.message || 'Command failed' };
    } finally {
      this._savingKey = null;
      this._scheduleRender();
    }
  }

  _commandPath(loadpointId) {
    return `power_sync/ev/vehicles/${encodeURIComponent(loadpointId)}/command`;
  }

  _metric(label, value) {
    return `
      <div class="metric">
        <div class="metric-label">${this._escHtml(label)}</div>
        <div class="metric-value">${this._escHtml(value)}</div>
      </div>
    `;
  }

  _loadpointLabel(loadpoint, index = null) {
    const name = String(loadpoint?.vehicle_name || loadpoint?.name || '').trim();
    if (name) return evCarName(name);
    const loadpoints = this._loadpoints();
    const resolvedIndex = index ?? loadpoints.findIndex((candidate) => candidate === loadpoint);
    if (resolvedIndex >= 0) return `Loadpoint ${resolvedIndex + 1}`;
    return 'EV Loadpoint';
  }

  _sourceLabel(loadpoint) {
    const mode = loadpoint?.source_mode;
    if (mode === 'solar_only') return 'Solar only';
    if (mode === 'limited_grid_solar') return 'Limited grid + solar';
    if (mode === 'full_grid_solar' || mode === 'grid_allowed') return 'Full grid + solar';
    if (loadpoint?.source === 'solar') return 'Solar';
    if (loadpoint?.source === 'grid') return 'Grid';
    return this._title(loadpoint?.source || mode || '');
  }

  _countdown(value) {
    if (!value) return '';
    const expires = new Date(value);
    if (Number.isNaN(expires.getTime())) return '';
    const remainingMs = expires.getTime() - Date.now();
    if (remainingMs <= 0) return 'Ending now';
    const totalMinutes = Math.ceil(remainingMs / 60000);
    const hours = Math.floor(totalMinutes / 60);
    const minutes = totalMinutes % 60;
    if (hours > 0) return `${hours}h ${minutes}m remaining`;
    return `${minutes}m remaining`;
  }

  _kw(value) {
    if (value === null || value === undefined || value === '') return '--';
    const number = Number(value);
    return Number.isFinite(number) ? `${number.toFixed(number >= 10 ? 1 : 2)} kW` : '--';
  }

  _amps(value, loadpoint = null) {
    if (value === null || value === undefined || value === '') return '--';
    const number = Number(value);
    if (Number.isFinite(number) && number > 0) return `${Math.round(number)} A`;
    const power = Number(loadpoint?.current_power_kw);
    if (Number.isFinite(power) && power > 0.05) return '--';
    return Number.isFinite(number) ? '0 A' : '--';
  }

  _soc(value) {
    if (value === null || value === undefined || value === '') return '--';
    const number = Number(value);
    return Number.isFinite(number) ? `${Math.round(number)}%` : '--';
  }

  _title(value) {
    const text = String(value || '').replace(/_/g, ' ').trim();
    return text ? text.replace(/\b\w/g, c => c.toUpperCase()) : '';
  }

  _escHtml(value) {
    return String(value ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  _escAttr(value) {
    return this._escHtml(value).replace(/'/g, '&#39;');
  }
}

if (!customElements.get('power-sync-ev-panel')) {
  customElements.define('power-sync-ev-panel', PowerSyncEVPanel);
}

// ─── PowerSyncLayout Custom Element ─────────────────────────────
// Viewport-fitting grid layout: 3 columns, fills available height.
// Chart cards flex to fill remaining space; control cards stay natural size.
// Scrolls only when content genuinely exceeds viewport.

class PowerSyncLayout extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: 'open' });
    this._cards = [];
    this._items = [];
    this._lanes = [];
    this._built = false;
    this._layoutQueued = false;
    this._resizeObserver = null;
    this._customizing = false;
    this._dragItem = null;
    this._pointerDrag = null;
    this._dragPlaceholder = null;
    this._showingHidden = false;
    this._storageKey = 'power-sync-dashboard-layout-v2';
    this._hiddenStorageKey = 'power-sync-dashboard-hidden-v1';
    this._appliedLayoutSignature = '';
    this._lastLayoutWidth = 0;
    this._lastLayoutColumnCount = 0;
    this._maxObservedHeight = 0;
    this._cardResizeHandler = () => this._handleCardResize();
  }

  setConfig(config) {
    this._config = config;
  }

  set hass(hass) {
    this._hass = hass;
    if (!this._built) this._buildLayout();
    for (const c of this._cards) c.hass = hass;
  }

  connectedCallback() {
    this.addEventListener('power-sync-card-resize', this._cardResizeHandler);
    if (!this._built) return;
    this._resetHeightLock();
    this._observeLayout();
    this._scheduleLayout();
  }

  disconnectedCallback() {
    this.removeEventListener('power-sync-card-resize', this._cardResizeHandler);
    if (this._resizeObserver) {
      this._resizeObserver.disconnect();
      this._resizeObserver = null;
    }
  }

  _observeLayout() {
    if (this._resizeObserver || !('ResizeObserver' in window)) return;
    this._resizeObserver = new ResizeObserver((entries) => {
      const entry = entries?.[0];
      const geometryChanged = this._scheduleLayoutForResize(entry);
      if (!geometryChanged) {
        this._updateHeightLock(entry?.contentRect?.height);
      } else {
        requestAnimationFrame(() => this._updateHeightLock(this.getBoundingClientRect().height));
      }
    });
    this._resizeObserver.observe(this);
  }

  _updateHeightLock(height) {
    const nextHeight = Math.ceil(Number(height) || 0);
    if (nextHeight <= 1 || nextHeight <= this._maxObservedHeight + 1) return;
    this._maxObservedHeight = nextHeight;
    this.style.minHeight = `${nextHeight}px`;
  }

  _resetHeightLock() {
    this._maxObservedHeight = 0;
    this.style.minHeight = '';
  }

  _handleCardResize() {
    this._resetHeightLock();
    this._scheduleLayout();
    requestAnimationFrame(() => this._updateHeightLock(this.getBoundingClientRect().height));
  }

  _scheduleLayout() {
    if (!this._built || this._layoutQueued) return;
    this._layoutQueued = true;
    requestAnimationFrame(() => {
      this._layoutQueued = false;
      this._balanceLayout();
    });
  }

  _columnCount() {
    const width = this.getBoundingClientRect().width || window.innerWidth || 0;
    return this._columnCountForWidth(width);
  }

  _columnCountForWidth(width) {
    const portrait = window.matchMedia?.('(orientation: portrait)')?.matches;
    if (width < 760 || (portrait && width < 1040)) return 1;
    if (width < 1280) return 2;
    return 3;
  }

  _scheduleLayoutForResize(entry) {
    const box = Array.isArray(entry?.contentBoxSize)
      ? entry.contentBoxSize[0]
      : entry?.contentBoxSize;
    const width = box?.inlineSize || entry?.contentRect?.width || this.getBoundingClientRect().width || window.innerWidth || 0;
    const columnCount = Math.min(
      this._columnCountForWidth(width),
      Math.max(1, this._layoutItems().length),
    );
    const widthDelta = Math.abs(width - this._lastLayoutWidth);
    const geometryChanged = Boolean(
      this._lastLayoutColumnCount && (
        columnCount !== this._lastLayoutColumnCount || widthDelta >= 80
      )
    );
    if (geometryChanged) this._resetHeightLock();
    if (
      this._lastLayoutColumnCount &&
      columnCount === this._lastLayoutColumnCount &&
      widthDelta < 80
    ) {
      return false;
    }
    this._scheduleLayout();
    return geometryChanged;
  }

  _flattenCards() {
    const columns = this._config?.columns || [];
    const ordered = columns.length === 3 ? [columns[1], columns[0], columns[2]] : columns;
    const cards = ordered.flatMap(column => column || []);
    if (!cards.some(card => card?.type === 'custom:power-sync-ev-panel')) {
      cards.push(_evPanel());
    }
    return cards;
  }

  _cardKeyParts(cardConfig) {
    const parts = [
      cardConfig.type,
      cardConfig.title,
      cardConfig.entity,
      cardConfig.name,
      cardConfig.card?.type,
      cardConfig.cards?.map(card => card.title || card.entity || card.type).join('|'),
    ].filter(Boolean);
    return parts;
  }

  _legacyCardKey(cardConfig, index) {
    return `${index}:${this._cardKeyParts(cardConfig).join(':')}`;
  }

  _cardKey(cardConfig, occurrence) {
    const base = this._cardKeyParts(cardConfig).join(':') || 'card';
    return occurrence > 0 ? `${base}#${occurrence}` : base;
  }

  _loadLayouts() {
    try {
      const saved = JSON.parse(localStorage.getItem(this._storageKey) || '{}');
      return saved && typeof saved === 'object' && !Array.isArray(saved) ? saved : {};
    } catch (_) {
      return {};
    }
  }

  _loadHiddenKeys() {
    try {
      const saved = JSON.parse(localStorage.getItem(this._hiddenStorageKey) || '[]');
      return new Set(Array.isArray(saved) ? saved.filter(Boolean) : []);
    } catch (_) {
      return new Set();
    }
  }

  _saveHiddenKeys(keys) {
    try {
      const unique = Array.from(new Set(keys)).filter(Boolean);
      if (unique.length === 0) {
        localStorage.removeItem(this._hiddenStorageKey);
      } else {
        localStorage.setItem(this._hiddenStorageKey, JSON.stringify(unique));
      }
    } catch (_) {}
  }

  _visibleItems() {
    return this._items.filter(item => item.dataset.hidden !== 'true');
  }

  _hiddenItems() {
    return this._items.filter(item => item.dataset.hidden === 'true');
  }

  _layoutItems() {
    return this._items.filter(item => item.dataset.hidden !== 'true' || this._showingHidden);
  }

  _syncHiddenKeys() {
    const savedKeys = this._loadHiddenKeys();
    const currentKeys = new Set(this._items.map(item => item.dataset.key));
    const legacyToCurrent = new Map(this._items
      .map(item => [item.dataset.legacyKey, item.dataset.key])
      .filter(([legacyKey]) => legacyKey));
    const normalized = new Set();

    for (const savedKey of savedKeys) {
      if (currentKeys.has(savedKey)) {
        normalized.add(savedKey);
      } else {
        const migratedKey = legacyToCurrent.get(savedKey);
        if (migratedKey) normalized.add(migratedKey);
      }
    }

    for (const item of this._items) {
      if (item.dataset.hidden === 'true') normalized.add(item.dataset.key);
    }
    for (const item of this._items) {
      item.dataset.hidden = normalized.has(item.dataset.key) ? 'true' : 'false';
    }
    this._saveHiddenKeys(Array.from(normalized));
  }

  _updateToolbarState() {
    const toolbar = this.shadowRoot.querySelector('.toolbar');
    if (!toolbar) return;
    toolbar.classList.toggle('active', this._customizing);
    const toggle = toolbar.querySelector('.toggle');
    if (toggle) toggle.textContent = this._customizing ? 'Done' : 'Customize layout';

    const hiddenCount = this._hiddenItems().length;
    if (hiddenCount === 0) this._showingHidden = false;
    const restoreHidden = toolbar.querySelector('.restore-hidden');
    if (restoreHidden) {
      restoreHidden.hidden = hiddenCount === 0;
      restoreHidden.textContent = this._showingHidden
        ? `Hide hidden (${hiddenCount})`
        : `Show hidden (${hiddenCount})`;
      restoreHidden.setAttribute('aria-pressed', this._showingHidden ? 'true' : 'false');
    }

    const hideDisabled = this._visibleItems().length <= 1;
    for (const item of this._items) {
      const isHidden = item.dataset.hidden === 'true';
      item.classList.toggle('hidden-preview', isHidden && this._showingHidden);
      const hideSurface = item.querySelector('.hide-surface');
      if (hideSurface) {
        hideSurface.disabled = !isHidden && hideDisabled;
        hideSurface.textContent = isHidden ? 'Unhide' : 'Hide';
        hideSurface.setAttribute('aria-label', isHidden ? 'Unhide dashboard card' : 'Hide dashboard card');
      }
    }
  }

  _saveOrder() {
    try {
      const count = String(this._lanes.length || this._columnCount());
      const layouts = this._loadLayouts();
      layouts[count] = this._lanes.map((lane) => Array.from(lane.children)
        .filter(item => item.classList.contains('item'))
        .map(item => item.dataset.key));
      localStorage.setItem(this._storageKey, JSON.stringify(layouts));
      this._appliedLayoutSignature = this._layoutSignature(layouts[count]);
    } catch (_) {}
  }

  _setCustomizing(enabled) {
    const wasShowingHidden = this._showingHidden;
    this._customizing = enabled;
    if (!enabled) {
      this._showingHidden = false;
      if (wasShowingHidden) this._resetHeightLock();
      for (const item of this._hiddenItems()) item.remove();
      if (wasShowingHidden) this._appliedLayoutSignature = '';
    }
    for (const item of this._items) {
      item.draggable = false;
      item.classList.toggle('customizing', enabled);
      item.classList.toggle('hidden-preview', item.dataset.hidden === 'true' && this._showingHidden);
      const dragSurface = item.querySelector('.drag-surface');
      if (dragSurface) dragSurface.draggable = false;
    }
    this._updateToolbarState();
    if (wasShowingHidden && !enabled) this._scheduleLayout();
  }

  _resetOrder() {
    this._cancelActiveDrag();
    this._resetHeightLock();
    try { localStorage.removeItem(this._storageKey); } catch (_) {}
    this._saveHiddenKeys([]);
    for (const item of this._items) item.dataset.hidden = 'false';
    this._items.sort((a, b) => Number(a.dataset.defaultIndex) - Number(b.dataset.defaultIndex));
    if (this._lanes.length) {
      this._rebuildLanes(this._lanes.length);
    }
    this._appliedLayoutSignature = '';
    this._updateToolbarState();
    this._scheduleLayout();
  }

  _hideItem(item) {
    if (item.dataset.hidden === 'true' || this._visibleItems().length <= 1) return;
    this._cancelActiveDrag();
    this._resetHeightLock();
    item.dataset.hidden = 'true';
    if (!this._showingHidden) item.remove();
    this._saveHiddenKeys(this._hiddenItems().map(hiddenItem => hiddenItem.dataset.key));
    this._appliedLayoutSignature = '';
    this._updateToolbarState();
    this._scheduleLayout();
  }

  _showHiddenItems() {
    this._cancelActiveDrag();
    if (this._hiddenItems().length === 0) return;
    this._resetHeightLock();
    this._showingHidden = !this._showingHidden;
    if (this._showingHidden) this._customizing = true;
    if (!this._showingHidden) {
      for (const item of this._hiddenItems()) item.remove();
    }
    for (const item of this._items) {
      item.classList.toggle('customizing', this._customizing);
      item.classList.toggle('hidden-preview', item.dataset.hidden === 'true' && this._showingHidden);
    }
    this._appliedLayoutSignature = '';
    this._updateToolbarState();
    this._scheduleLayout();
  }

  _unhideItem(item) {
    if (item.dataset.hidden !== 'true') return;
    this._cancelActiveDrag();
    this._resetHeightLock();
    item.dataset.hidden = 'false';
    this._saveHiddenKeys(this._hiddenItems().map(hiddenItem => hiddenItem.dataset.key));
    this._appliedLayoutSignature = '';
    this._updateToolbarState();
    this._scheduleLayout();
  }

  _toggleItemHidden(item) {
    if (item.dataset.hidden === 'true') {
      this._unhideItem(item);
    } else {
      this._hideItem(item);
    }
  }

  _renderedItemCount() {
    return this._lanes.reduce((sum, lane) => (
      sum + Array.from(lane.children).filter(child => child.classList.contains('item')).length
    ), 0);
  }

  _laneAtPoint(x, y) {
    return this._lanes.find(lane => {
      const rect = lane.getBoundingClientRect();
      return x >= rect.left && x <= rect.right && y >= rect.top && y <= rect.bottom;
    });
  }

  _laneForDragPoint(x, y) {
    const directLane = this._laneAtPoint(x, y);
    if (directLane) return directLane;

    const grid = this.shadowRoot.querySelector('.grid');
    const gridRect = grid?.getBoundingClientRect();
    if (!gridRect || x < gridRect.left || x > gridRect.right || y < gridRect.top - 80) return null;

    let nearestLane = null;
    let nearestDistance = Infinity;
    for (const lane of this._lanes) {
      const rect = lane.getBoundingClientRect();
      const centerX = rect.left + rect.width / 2;
      const distance = Math.abs(x - centerX);
      if (distance < nearestDistance) {
        nearestDistance = distance;
        nearestLane = lane;
      }
    }
    return nearestLane;
  }

  _clearDragStyles(item) {
    item.classList.remove('dragging');
    item.style.position = '';
    item.style.left = '';
    item.style.top = '';
    item.style.width = '';
    item.style.height = '';
    item.style.zIndex = '';
    item.style.pointerEvents = '';
    item.style.transform = '';
  }

  _positionDragItem(event) {
    if (!this._dragItem || !this._pointerDrag?.active) return;
    const x = event.clientX - this._pointerDrag.offsetX;
    const y = event.clientY - this._pointerDrag.offsetY;
    this._dragItem.style.transform = `translate3d(${Math.round(x)}px, ${Math.round(y)}px, 0)`;
  }

  _beginPointerReorder(item, event) {
    const rect = item.getBoundingClientRect();
    const placeholder = document.createElement('div');
    placeholder.className = 'drag-placeholder';
    placeholder.style.height = `${rect.height}px`;

    item.parentElement?.insertBefore(placeholder, item.nextSibling);
    this._dragPlaceholder = placeholder;
    this._dragItem = item;

    this._pointerDrag.active = true;
    this._pointerDrag.offsetX = event.clientX - rect.left;
    this._pointerDrag.offsetY = event.clientY - rect.top;

    item.classList.add('dragging');
    item.style.position = 'fixed';
    item.style.left = '0';
    item.style.top = '0';
    item.style.width = `${rect.width}px`;
    item.style.height = `${rect.height}px`;
    item.style.zIndex = '999';
    item.style.pointerEvents = 'none';

    this._positionDragItem(event);
    this._placePlaceholder(event.clientX, event.clientY);
  }

  _placePlaceholder(x, y) {
    if (!this._dragPlaceholder) return;
    const lane = this._laneForDragPoint(x, y);
    if (!lane) return;

    const candidates = Array.from(lane.children).filter(child => (
      child !== this._dragItem &&
      child !== this._dragPlaceholder &&
      child.classList.contains('item')
    ));
    const before = candidates.find((child) => {
      const rect = child.getBoundingClientRect();
      return y < rect.top + rect.height / 2;
    });
    lane.insertBefore(this._dragPlaceholder, before || null);
  }

  _dropPointerReorder(item) {
    if (!this._dragPlaceholder) return;
    this._dragPlaceholder.parentElement?.insertBefore(item, this._dragPlaceholder);
    this._dragPlaceholder.remove();
    this._dragPlaceholder = null;
    this._clearDragStyles(item);
    this._dragItem = null;
    this._resetHeightLock();
    this._saveOrder();
  }

  _cancelActiveDrag() {
    if (!this._dragItem) {
      this._dragPlaceholder?.remove();
      this._dragPlaceholder = null;
      this._pointerDrag = null;
      return;
    }

    if (this._dragPlaceholder) {
      this._dragPlaceholder.parentElement?.insertBefore(this._dragItem, this._dragPlaceholder);
      this._dragPlaceholder.remove();
      this._dragPlaceholder = null;
    }
    this._clearDragStyles(this._dragItem);
    this._dragItem = null;
    this._pointerDrag = null;
  }

  _startPointerDrag(item, event, captureTarget = item) {
    if (!this._customizing || event.button > 0) return;
    event.preventDefault();
    this._pointerDrag = {
      active: false,
      item,
      startX: event.clientX,
      startY: event.clientY,
    };
    captureTarget.setPointerCapture?.(event.pointerId);
  }

  _updatePointerDrag(item, event) {
    if (!this._pointerDrag || this._pointerDrag.item !== item) return;
    const distance = Math.hypot(event.clientX - this._pointerDrag.startX, event.clientY - this._pointerDrag.startY);
    if (!this._pointerDrag.active && distance < 8) return;
    if (!this._pointerDrag.active) {
      this._beginPointerReorder(item, event);
      return;
    }
    event.preventDefault();
    this._positionDragItem(event);
    this._placePlaceholder(event.clientX, event.clientY);
  }

  _finishPointerDrag(item) {
    if (!this._pointerDrag || this._pointerDrag.item !== item) return;
    if (this._pointerDrag.active) {
      this._dropPointerReorder(item);
    } else {
      this._clearDragStyles(item);
    }
    this._pointerDrag = null;
  }

  _cancelPointerDrag(item) {
    if (!this._pointerDrag || this._pointerDrag.item !== item) return;
    this._cancelActiveDrag();
  }

  _savedLayout(count) {
    const layoutKey = String(count);
    const layout = this._loadLayouts()[layoutKey];
    if (!Array.isArray(layout) || layout.length !== count) return null;
    if (!layout.every(lane => Array.isArray(lane))) return null;

    const visibleItems = this._layoutItems();
    const currentKeys = new Set(visibleItems.map(item => item.dataset.key));
    const legacyToCurrent = new Map(visibleItems
      .map(item => [item.dataset.legacyKey, item.dataset.key])
      .filter(([legacyKey]) => legacyKey));
    const normalized = Array.from({ length: count }, () => []);
    const placed = new Set();
    let changed = false;

    layout.forEach((lane, laneIndex) => {
      lane.forEach((savedKey) => {
        let key = savedKey;
        if (!currentKeys.has(key)) {
          const migratedKey = legacyToCurrent.get(savedKey);
          if (!migratedKey) {
            changed = true;
            return;
          }
          key = migratedKey;
          changed = true;
        }
        if (placed.has(key)) {
          changed = true;
          return;
        }
        normalized[laneIndex].push(key);
        placed.add(key);
      });
    });

    const missingItems = visibleItems
      .filter(item => !placed.has(item.dataset.key))
      .sort((a, b) => Number(a.dataset.defaultIndex) - Number(b.dataset.defaultIndex));
    if (missingItems.length > 0) changed = true;
    for (const item of missingItems) {
      const laneIndex = normalized
        .map((lane, index) => ({ index, length: lane.length }))
        .sort((a, b) => a.length - b.length || a.index - b.index)[0].index;
      normalized[laneIndex].push(item.dataset.key);
      placed.add(item.dataset.key);
    }

    if (placed.size === currentKeys.size && !changed) return normalized;
    if (placed.size === 0) return null;

    try {
      const layouts = this._loadLayouts();
      layouts[layoutKey] = normalized;
      localStorage.setItem(this._storageKey, JSON.stringify(layouts));
    } catch (_) {}
    this._appliedLayoutSignature = '';
    return normalized;
  }

  _layoutSignature(layout) {
    return JSON.stringify(layout || []);
  }

  _currentLaneLayout() {
    return this._lanes.map((lane) => Array.from(lane.children)
      .filter(item => item.classList.contains('item'))
      .map(item => item.dataset.key));
  }

  _applyLaneLayout(layout) {
    const signature = this._layoutSignature(layout);
    if (
      this._appliedLayoutSignature === signature &&
      this._layoutSignature(this._currentLaneLayout()) === signature
    ) {
      return;
    }

    const byKey = new Map(this._layoutItems().map(item => [item.dataset.key, item]));
    const placed = new Set();
    layout.forEach((keys, laneIndex) => {
      const lane = this._lanes[laneIndex];
      if (!lane) return;
      keys.forEach((key) => {
        const item = byKey.get(key);
        if (!item || placed.has(item)) return;
        lane.appendChild(item);
        placed.add(item);
      });
    });

    const heights = this._lanes.map(lane => lane.getBoundingClientRect().height || 0);
    this._layoutItems()
      .filter(item => !placed.has(item))
      .sort((a, b) => Number(a.dataset.defaultIndex) - Number(b.dataset.defaultIndex))
      .forEach((item) => {
        const laneIndex = heights.indexOf(Math.min(...heights));
        this._lanes[laneIndex].appendChild(item);
        heights[laneIndex] += item.getBoundingClientRect().height || item.scrollHeight || 180;
      });
    this._appliedLayoutSignature = this._layoutSignature(this._currentLaneLayout());
  }

  _balanceLayout() {
    const visibleItems = this._layoutItems();
    if (!visibleItems.length) {
      const grid = this.shadowRoot.querySelector('.grid');
      if (grid) {
        grid.style.setProperty('--ps-lane-count', '1');
        grid.innerHTML = '<div class="empty">All dashboard sections are hidden.</div>';
      }
      this._lanes = [];
      return;
    }

    const count = Math.min(this._columnCount(), visibleItems.length);
    this._lastLayoutColumnCount = count;
    this._lastLayoutWidth = this.getBoundingClientRect().width || window.innerWidth || 0;
    if (this._lanes.length !== count) {
      this._rebuildLanes(count);
    }

    const renderedItemCount = this._renderedItemCount();
    if (this._customizing && renderedItemCount === visibleItems.length) return;

    const savedLayout = this._savedLayout(count);
    if (savedLayout) {
      this._applyLaneLayout(savedLayout);
      return;
    }

    const heights = new Array(count).fill(0);
    const sortedItems = [...visibleItems].sort((a, b) => Number(a.dataset.defaultIndex) - Number(b.dataset.defaultIndex));
    for (const item of sortedItems) {
      const laneIndex = heights.indexOf(Math.min(...heights));
      this._lanes[laneIndex].appendChild(item);
      heights[laneIndex] += item.getBoundingClientRect().height || item.scrollHeight || 180;
    }
  }

  _rebuildLanes(count) {
    const grid = this.shadowRoot.querySelector('.grid');
    if (!grid) return;
    grid.innerHTML = '';
    grid.style.setProperty('--ps-lane-count', String(count));
    this._lanes = [];
    this._appliedLayoutSignature = '';
    for (let i = 0; i < count; i++) {
      const lane = document.createElement('div');
      lane.className = 'lane';
      this._lanes.push(lane);
      grid.appendChild(lane);
    }
  }

  async _buildLayout() {
    if (this._built) return;
    this._built = true;

    const root = this.shadowRoot;
    const style = document.createElement('style');
    style.textContent = `
      :host {
        display: block;
        width: 100%;
        --ps-dashboard-gap: clamp(8px, 1.2vw, 14px);
      }
      .grid {
        display: grid;
        grid-template-columns: repeat(var(--ps-lane-count, 3), minmax(0, 1fr));
        gap: var(--ps-dashboard-gap);
        padding: var(--ps-dashboard-gap);
        align-items: start;
        box-sizing: border-box;
        width: 100%;
        max-width: 1900px;
        margin: 0 auto;
      }
      .lane {
        display: flex;
        flex-direction: column;
        gap: var(--ps-dashboard-gap);
        min-width: 0;
      }
      .item,
      .item > * {
        min-width: 0;
      }
      .toolbar {
        display: flex;
        justify-content: flex-end;
        gap: 8px;
        width: 100%;
        max-width: 1900px;
        margin: 0 auto;
        padding: var(--ps-dashboard-gap) var(--ps-dashboard-gap) 0;
        box-sizing: border-box;
      }
      .toolbar button {
        border: 1px solid var(--divider-color, rgba(255,255,255,0.16));
        border-radius: 8px;
        background: var(--ha-card-background, var(--card-background-color, #1c1c1c));
        color: var(--primary-text-color, #fff);
        font: inherit;
        font-size: 12px;
        font-weight: 600;
        line-height: 1;
        padding: 8px 10px;
        cursor: pointer;
      }
      .toolbar.active .toggle {
        border-color: var(--primary-color, #03a9f4);
        color: var(--primary-color, #03a9f4);
      }
      .item {
        position: relative;
      }
      .item.customizing {
        cursor: default;
        outline: 1px dashed color-mix(in srgb, var(--primary-color, #03a9f4) 60%, transparent);
        outline-offset: 3px;
        border-radius: 10px;
      }
      .drag-surface {
        display: none;
        position: absolute;
        top: 8px;
        right: 8px;
        min-width: 44px;
        min-height: 32px;
        padding: 0 9px;
        appearance: none;
        border-radius: 999px;
        border: 0;
        background: color-mix(in srgb, var(--primary-color, #03a9f4) 85%, black);
        color: white;
        font: inherit;
        font-size: 10px;
        font-weight: 700;
        line-height: 32px;
        text-align: center;
        z-index: 20;
        cursor: grab;
        touch-action: none;
        user-select: none;
      }
      .hide-surface {
        display: none;
        position: absolute;
        top: 8px;
        right: 62px;
        min-width: 44px;
        min-height: 32px;
        padding: 0 9px;
        appearance: none;
        border-radius: 999px;
        border: 0;
        background: color-mix(in srgb, var(--error-color, #db4437) 82%, black);
        color: white;
        font: inherit;
        font-size: 10px;
        font-weight: 700;
        line-height: 32px;
        text-align: center;
        z-index: 20;
        cursor: pointer;
        touch-action: manipulation;
        user-select: none;
      }
      .item.customizing .drag-surface {
        display: block;
      }
      .item.customizing .hide-surface {
        display: block;
      }
      .hide-surface:disabled {
        opacity: 0.45;
        cursor: not-allowed;
      }
      .item.hidden-preview {
        opacity: 0.58;
      }
      .item.hidden-preview .hide-surface {
        background: color-mix(in srgb, var(--primary-color, #03a9f4) 85%, black);
      }
      .item.dragging {
        opacity: 0.55;
        cursor: grabbing;
        touch-action: none;
        margin: 0;
        will-change: transform;
      }
      .item.dragging .drag-surface {
        cursor: grabbing;
      }
      .drag-placeholder {
        min-height: 84px;
        border: 2px dashed color-mix(in srgb, var(--primary-color, #03a9f4) 68%, transparent);
        border-radius: 10px;
        background: color-mix(in srgb, var(--primary-color, #03a9f4) 10%, transparent);
        box-sizing: border-box;
      }
      .empty {
        padding: 24px;
        color: var(--secondary-text-color, #888);
        text-align: center;
      }
      @media (max-width: 760px) {
        .grid {
          padding: 6px;
        }
      }
    `;
    root.appendChild(style);

    const toolbar = document.createElement('div');
    toolbar.className = 'toolbar';
    toolbar.innerHTML = `
      <button class="toggle" type="button">Customize layout</button>
      <button class="restore-hidden" type="button" hidden>Show hidden (0)</button>
      <button class="reset" type="button">Reset layout</button>
    `;
    toolbar.querySelector('.toggle').addEventListener('click', () => this._setCustomizing(!this._customizing));
    toolbar.querySelector('.restore-hidden').addEventListener('click', () => this._showHiddenItems());
    toolbar.querySelector('.reset').addEventListener('click', () => this._resetOrder());
    root.appendChild(toolbar);

    const grid = document.createElement('div');
    grid.className = 'grid';
    root.appendChild(grid);

    this._observeLayout();

    let helpers;
    try { helpers = await window.loadCardHelpers(); } catch (_) {}

    const keyOccurrences = new Map();
    const hiddenKeys = this._loadHiddenKeys();
    for (const [index, cardConfig] of this._flattenCards().entries()) {
      const baseKey = this._cardKeyParts(cardConfig).join(':') || 'card';
      const occurrence = keyOccurrences.get(baseKey) || 0;
      keyOccurrences.set(baseKey, occurrence + 1);
      const cardKey = this._cardKey(cardConfig, occurrence);
      const legacyKey = this._legacyCardKey(cardConfig, index);

      const item = document.createElement('div');
      item.className = 'item';
      item.dataset.defaultIndex = String(index);
      item.dataset.key = cardKey;
      item.dataset.legacyKey = legacyKey;
      item.dataset.hidden = hiddenKeys.has(cardKey) || hiddenKeys.has(legacyKey) ? 'true' : 'false';
      item.addEventListener('dragstart', (event) => event.preventDefault());

      const dragSurface = document.createElement('button');
      dragSurface.className = 'drag-surface';
      dragSurface.type = 'button';
      dragSurface.textContent = 'Drag';
      dragSurface.setAttribute('aria-label', 'Drag dashboard card');
      dragSurface.addEventListener('dragstart', (event) => {
        event.stopPropagation();
        event.preventDefault();
      });
      dragSurface.addEventListener('click', (event) => {
        event.stopPropagation();
        event.preventDefault();
      });
      dragSurface.addEventListener('pointerdown', (event) => {
        event.stopPropagation();
        this._startPointerDrag(item, event, dragSurface);
      });
      dragSurface.addEventListener('pointermove', (event) => {
        event.stopPropagation();
        this._updatePointerDrag(item, event);
      });
      dragSurface.addEventListener('pointerup', (event) => {
        event.stopPropagation();
        this._finishPointerDrag(item);
      });
      dragSurface.addEventListener('pointercancel', (event) => {
        event.stopPropagation();
        this._cancelPointerDrag(item);
      });

      const hideSurface = document.createElement('button');
      hideSurface.className = 'hide-surface';
      hideSurface.type = 'button';
      hideSurface.textContent = 'Hide';
      hideSurface.setAttribute('aria-label', 'Hide dashboard card');
      hideSurface.addEventListener('click', (event) => {
        event.stopPropagation();
        event.preventDefault();
        this._toggleItemHidden(item);
      });

      let card;
      try {
        card = helpers
          ? await helpers.createCardElement(cardConfig)
          : document.createElement(cardConfig.type);
        if (!helpers && card.setConfig) card.setConfig(cardConfig);
      } catch (err) {
        card = document.createElement('hui-error-card');
        try { card.setConfig({ type: 'error', error: err.message, origConfig: cardConfig }); } catch (_) {}
      }

      if (this._hass) card.hass = this._hass;
      this._cards.push(card);
      item.appendChild(card);
      item.appendChild(hideSurface);
      item.appendChild(dragSurface);
      this._items.push(item);
    }

    this._syncHiddenKeys();
    this._updateToolbarState();
    this._scheduleLayout();
    setTimeout(() => this._scheduleLayout(), 250);
    setTimeout(() => this._scheduleLayout(), 1000);
  }

  getCardSize() { return 12; }
}

if (!customElements.get('power-sync-layout')) {
  customElements.define('power-sync-layout', PowerSyncLayout);
}

// ─── Dashboard Strategy ─────────────────────────────────────────

function _registeredPowerSyncControl(hass, registry, domain, suffix) {
  return registry.find(row => row.platform === 'power_sync' && !row.disabled_by
    && row.entity_id?.startsWith(`${domain}.`) && row.unique_id?.endsWith(`_${suffix}`)
    && hass.states[row.entity_id])?.entity_id || null;
}

class PowerSyncStrategy {
  static async generate(config, hass) {
    // Check for HACS custom elements — use synchronous check first (instant if loaded),
    // then check Lovelace resources as fallback (installed but not yet loaded).
    // Never block dashboard generation on element loading — always generate cards
    // and let HA show "custom element not found" if truly missing.
    const requiredCards = [
      { element: 'button-card', name: 'button-card', hacs: 'button-card' },
      { element: 'power-flow-card-plus', name: 'power-flow-card-plus', hacs: 'power-flow-card-plus', optional: true },
    ];

    // Check if resource is registered in Lovelace (works even before element loads)
    const lovelaceResources = [];
    try {
      const lr = await hass.callWS({ type: 'lovelace/resources' });
      if (Array.isArray(lr)) lovelaceResources.push(...lr);
    } catch (_) { /* YAML mode — skip */ }

    // Consent cards must use this release rather than a cached older module.
    _loadPowerSyncSupport(lovelaceResources);

    let forcePowerEntityId = null;
    let solarPermissionEntityId = null;
    let teslaControlMethodEntityId = null;
    let registryRows = [];
    try {
      const registry = await hass.callWS({ type: 'config/entity_registry/list' });
      if (Array.isArray(registry)) registryRows = registry;
      solarPermissionEntityId = _registeredPowerSyncControl(
        hass, registry, 'switch', 'on_grid_solar_curtailment'
      );
      teslaControlMethodEntityId = _registeredPowerSyncControl(
        hass, registry, 'select', 'tesla_control_method'
      );
      forcePowerEntityId = registry.find(row => row.platform === 'power_sync'
        && row.unique_id?.endsWith('_force_power_kw') && !row.disabled_by
        && hass.states[row.entity_id])?.entity_id || null;
    } catch (_) { /* The canonical entity remains a compatible fallback. */ }

    const loaded = {};
    for (const c of requiredCards) {
      // Already registered as custom element
      if (customElements.get(c.element)) {
        loaded[c.element] = true;
        continue;
      }
      // Registered as Lovelace resource (installed via HACS, just not loaded yet)
      const resourceNames = [
        c.element,
        c.hacs,
        c.element.replace(/-/g, ''),
        c.hacs?.replace(/-/g, ''),
      ]
        .filter(Boolean)
        .map(name => name.toLowerCase());
      const inResources = lovelaceResources.some(r => {
        const url = String(r.url || '').toLowerCase();
        return resourceNames.some(name => url.includes(name));
      });
      loaded[c.element] = inResources;
    }

    const missing = requiredCards.filter(c => !loaded[c.element] && !c.optional);
    // Use detected state for optional cards; always generate required cards
    const hasButton = true;
    const hasFlowCard = true;
    // Built-in energy flow card is always available (power-sync-energy-flow.js)
    const hasTeslaFlow = true;

    const isAvailableState = (id) => {
      const s = (hass.states || {})[id];
      return s && s.state !== 'unavailable' && s.state !== 'unknown';
    };

    // Entity resolver - tries power_sync_ prefixed first, then HA-renamed
    // PowerSync sensors such as sensor.powersync_amber_battery_level.
    // Handles mixed installs where some entities have the prefix and others don't.
    const e = (name) => {
      const prefixed = `sensor.power_sync_${name}`;
      const bare = `sensor.${name}`;
      const tail = `_${name}`;
      const candidates = [];
      for (const id of [prefixed, bare]) {
        if (hass.states[id]) candidates.push(id);
      }
      for (const id of Object.keys(hass.states || {})) {
        if (!id.startsWith('sensor.')) continue;
        const objectId = id.slice('sensor.'.length);
        if (!objectId.endsWith(tail)) continue;
        if (!objectId.startsWith('power_sync_') && !objectId.startsWith('powersync_')) continue;
        candidates.push(id);
      }
      const unique = Array.from(new Set(candidates));
      if (unique.length === 0) return prefixed;
      return unique.sort((a, b) => {
        const score = (id) => {
          if (isAvailableState(id)) return 0;
          return 1;
        };
        const nameScore = (id) => {
          if (id === prefixed) return 0;
          if (id.startsWith('sensor.powersync_')) return 1;
          if (id.startsWith('sensor.power_sync_')) return 2;
          if (id === bare) return 3;
          return 4;
        };
        return (
          score(a) - score(b) ||
          nameScore(a) - nameScore(b) ||
          a.length - b.length ||
          a.localeCompare(b)
        );
      })[0];
    };

    // Entity existence + availability helper
    const has = (id) => isAvailableState(id);

    // Shorthand: resolve then check
    const hasE = (name) => has(e(name));

    // Existence-only check.  Monetary totals legitimately report `unknown`
    // while priced coverage is incomplete; a row that exists must keep its
    // place in the card and show Unknown rather than silently deleting the
    // control the user is looking for.  Keep `hasE` for cards that are
    // meaningless without a live value.
    const hasEntityE = (name) => (hass.states || {})[e(name)] !== undefined;

    const findSensor = (nameOrNames) => {
      const names = (Array.isArray(nameOrNames) ? nameOrNames : [nameOrNames])
        .map((name) => String(name || '').trim())
        .filter(Boolean);
      if (names.length === 0) return null;

      const directMatches = [];
      for (const name of names) {
        for (const id of [`sensor.power_sync_${name}`, `sensor.${name}`]) {
          if (hass.states[id]) directMatches.push(id);
        }
      }

      const tails = names.map((name) => `_${name}`);
      const suffixMatches = Object.keys(hass.states || {}).filter((id) => {
        if (!id.startsWith('sensor.')) return false;
        const objectId = id.slice('sensor.'.length);
        return names.includes(objectId) || tails.some((tail) => objectId.endsWith(tail));
      });
      const candidates = Array.from(new Set([...directMatches, ...suffixMatches]));
      if (candidates.length === 0) return null;

      const available = candidates.filter(has);
      const pool = available.length > 0 ? available : candidates;
      return pool.sort((a, b) => {
        const score = (id) => {
          if (id.startsWith('sensor.power_sync_')) return 0;
          if (id.includes('goodwe') || id.includes('foxess')) return 1;
          return 2;
        };
        return score(a) - score(b) || a.length - b.length || a.localeCompare(b);
      })[0];
    };

    const findProviderSensor = (provider, suffixOrSuffixes) => {
      const providerKey = String(provider || '').trim().toLowerCase();
      const suffixes = (Array.isArray(suffixOrSuffixes) ? suffixOrSuffixes : [suffixOrSuffixes])
        .map((suffix) => String(suffix || '').trim())
        .filter(Boolean);
      if (!providerKey || suffixes.length === 0) return null;

      const directMatches = [];
      for (const suffix of suffixes) {
        const ids = [
          `sensor.power_sync_${providerKey}_${suffix}`,
          `sensor.powersync_${providerKey}_${suffix}`,
        ];
        if (providerKey === 'globird') {
          ids.push(`sensor.power_sync_${suffix}`, `sensor.powersync_${suffix}`);
        }
        for (const id of ids) {
          if (hass.states[id]) directMatches.push(id);
        }
      }

      const suffixMatches = Object.keys(hass.states || {}).filter((id) => {
        if (!id.startsWith('sensor.')) return false;
        const objectId = id.slice('sensor.'.length);
        const providerPrefixes = [
          `power_sync_${providerKey}_`,
          `powersync_${providerKey}_`,
        ];
        if (providerKey === 'globird') {
          providerPrefixes.push('power_sync_service_', 'powersync_service_');
        }
        if (!providerPrefixes.some((prefix) => objectId.startsWith(prefix))) {
          return false;
        }
        return suffixes.some((suffix) => objectId.endsWith(`_${suffix}`));
      });

      const candidates = Array.from(new Set([...directMatches, ...suffixMatches]));
      if (candidates.length === 0) return null;
      const available = candidates.filter(has);
      const pool = available.length > 0 ? available : candidates;
      return pool.sort((a, b) => {
        const directScore = (id) => directMatches.includes(id) ? 0 : 1;
        return directScore(a) - directScore(b) || a.length - b.length || a.localeCompare(b);
      })[0];
    };

    const hasProviderSensor = (provider, suffixOrSuffixes) => {
      const id = findProviderSensor(provider, suffixOrSuffixes);
      return !!(id && has(id));
    };

    // Domain-aware entity finder used by the Tesla Energy Site controls section.
    // The new Tesla entities use _attr_has_entity_name=True, so HA composes
    // their entity_ids from the device name (e.g. "Home" → home_backup_reserve)
    // rather than the suggested object_id. This helper scans hass.states for
    // an AVAILABLE match first, to avoid surfacing orphaned entities that
    // HA left in the registry from a prior capability-probe result but which
    // are now unavailable because the feature is no longer supported.
    const isAvailable = (id) => {
      const s = (hass.states || {})[id];
      return s && s.state !== 'unavailable' && s.state !== 'unknown';
    };
    const findEntity = (domain, suffix) => {
      if (domain === 'select' && suffix === 'tesla_control_method' && teslaControlMethodEntityId) return teslaControlMethodEntityId;
      if (domain === 'switch' && suffix === 'on_grid_solar_curtailment' && solarPermissionEntityId) return solarPermissionEntityId;
      const direct = `${domain}.power_sync_${suffix}`;
      if (isAvailable(direct)) return direct;
      const prefix = `${domain}.`;
      const tail = `_${suffix}`;
      // Fallback only matches entities that look Tesla/Powerwall/energy-site related
      // to avoid grabbing unrelated entities from GoodWe, Sigenergy, etc.
      const isTeslaLike = (key) =>
        key.startsWith(`${domain}.power_sync_`) ||
        key.includes('powerwall') ||
        key.includes('tesla') ||
        key.includes('energy_site') ||
        key.includes('teslemetry');
      // First pass: prefer available Tesla-like states
      for (const key of Object.keys(hass.states || {})) {
        if (!key.startsWith(prefix)) continue;
        if (!key.endsWith(tail)) continue;
        if (!isTeslaLike(key)) continue;
        if (isAvailable(key)) return key;
      }
      // Second pass: fall back to temporarily unavailable Tesla-like states
      // (coordinator startup), but never match unrelated integrations.
      for (const key of Object.keys(hass.states || {})) {
        if (!key.startsWith(prefix)) continue;
        if (key.endsWith(tail) && isTeslaLike(key)) return key;
      }
      return null;
    };

    // Find every VPP program switch (one switch per Tesla program enrollment),
    // filtering out orphaned unavailable registry entries.
    const findVppSwitches = () => {
      const matches = new Set();
      for (const key of Object.keys(hass.states || {})) {
        if (!key.startsWith('switch.') || !key.includes('_vpp_')) continue;
        if (isAvailable(key)) matches.add(key);
      }
      return Array.from(matches);
    };

    // ── 3-column layout: left (controls/status), center (flow/charts), right (prices/energy) ──
    const left = [];
    const center = [];
    const right = [];

    // --- Left Column: Price Gauges ---
    if (hasE('current_import_price')) {
      left.push(_priceGauges(e, hass));
    }

    // --- Left Column: Battery Controls (requires button-card) ---
    if (hass.states[e('amber_override')]) {
      left.push(_amberBatteryControls(e, findEntity, hass));
    } else if (hasButton && (hasE('battery_level') || hasE('battery_power'))) {
      left.push(_batteryControls(hass, forcePowerEntityId));
    }

    // --- Left Column: Tesla Energy Site Controls (v2.10.0+) ---
    // Groups backup reserve, operation mode, grid export rule, grid charging,
    // storm watch, off-grid EV reserve, and any VPP program switches into one
    // card. Each row is only added if the corresponding entity exists, so the
    // section gracefully scales from a basic Powerwall (4 rows) to a US site
    // with VPP enrollment (8+ rows).
    //
    // Gated through the Tesla-aware entity resolver. HA may compose these IDs
    // from the device name, or from the newer power_sync_tesla_* object IDs, so
    // direct power_sync_backup_reserve / power_sync_operation_mode checks miss
    // valid Tesla controls.
    {
      const _hasTesla = !!(
        findEntity('number', 'backup_reserve') ||
        findEntity('select', 'operation_mode')
      );
      if (_hasTesla) {
        const teslaSection = _teslaEnergySiteControls(findEntity, findVppSwitches);
        if (teslaSection) left.push(teslaSection);
        const powerwallStatus = _powerwallStatus(e, hasE);
        if (powerwallStatus) left.push(powerwallStatus);
      }
    }

    // --- Left Column: Optimizer Status (requires button-card) ---
    if (hasButton && hasE('optimization_status')) {
      left.push(_optimizerStatus(e, false, false, findEntity('switch', 'monitoring_mode')));
      center.push(_optimizationPlan(e));
      center.push(_aiPlanExplanation());
    }

    // --- Center Column: Power Flow ---
    if (hasTeslaFlow && hasEntityE('solar_power')) {
      center.push(_teslaStyleFlow(e, hass, findSensor));
    } else if (hasFlowCard && hasEntityE('solar_power')) {
      center.push(_powerFlow(e));
    }

    // --- Center Column: EV Dashboard Panel ---
    center.push(_evPanel());

    // --- Right Column: Actual Price History (independent of the TOU model) ---
    if (hasE('current_import_price')) {
      right.push(_priceChart(e, hass));
    }

    // --- Right Column: TOU Schedule (uses PowerSyncChart) ---
    if (hasE('tariff_schedule')) {
      right.push(_touSchedule(e, hass));
    }

    // --- Center Column: LP Forecast Summary ---
    if (hasE('lp_solar_forecast')) {
      center.push(_lpForecastSummary(e, has));
    }

    // --- Center Column: Load Forecast Today/Tomorrow ---
    if (hasE('load_forecast_today_remaining') || hasE('load_forecast_tomorrow')) {
      const loadForecastEntities = [];
      if (hasE('load_forecast_today_remaining')) {
        loadForecastEntities.push({
          entity: e('load_forecast_today_remaining'),
          name: 'Usage Today (Remaining)',
          icon: 'mdi:home-lightning-bolt-outline',
        });
      }
      if (hasE('load_forecast_tomorrow')) {
        loadForecastEntities.push({
          entity: e('load_forecast_tomorrow'),
          name: 'Usage Tomorrow',
          icon: 'mdi:home-clock-outline',
        });
      }
      if (hasE('away_mode')) {
        loadForecastEntities.push({
          entity: e('away_mode'),
          name: 'Away Mode',
          icon: 'mdi:home-export-outline',
        });
      }
      center.push({
        type: 'entities',
        title: 'Load Forecast',
        show_header_toggle: false,
        entities: loadForecastEntities,
      });
    }

    // --- Center Column: LP Price Chart (48h) ---
    if (hasE('lp_import_price_forecast')) {
      center.push(_lpPriceChart(e, hass));
    }

    // --- Right Column: LP Solar & Load Chart (48h) ---
    if (hasE('lp_solar_forecast')) {
      right.push(_lpSolarLoadChart(e));
    }

    // --- Left Column: Curtailment Status (requires button-card) ---
    const hasDC = hasE('solar_curtailment');
    const hasAC = hasE('inverter_status');
    if (hasButton && (hasDC || hasAC)) {
      left.push(_curtailmentStatus(e, hasDC, hasAC));
    }

    // --- Left Column: AC Inverter Controls (requires button-card) ---
    if (hasButton && hasAC) {
      left.push(_acInverterControls(e));
    }

    // --- Left Column: PV String Sensors ---
    {
      const pvStringCard = _pvStringSensors(e, hass, findSensor);
      if (pvStringCard) left.push(pvStringCard);
    }

    // --- Right Column: selected upstream battery integration details ---
    // PowerSync keeps its normalized entities as the public contract and
    // references the original upstream entities here, avoiding duplicate HA
    // recorder rows. Canonical flow entities already shown above are omitted.
    if (hasE('battery_integration_details')) {
      const detailsEntity = e('battery_integration_details');
      const detailsState = (hass.states || {})[detailsEntity];
      const attrs = (detailsState && detailsState.attributes) || {};
      const groups = attrs.groups || {};
      const canonical = new Set(Object.values(attrs.canonical_entities || {}));
      const categoryLabels = {
        battery: 'Battery Details',
        solar: 'Solar Strings & MPPT',
        grid: 'Grid & Phases',
        load: 'Home & Loads',
        inverter: 'Inverter & Backup',
        energy: 'Energy Totals',
        diagnostics: 'Temperature, Health & Status',
        charger: 'Chargers',
        other: 'Additional System Details',
      };
      const categoryOrder = [
        'battery', 'solar', 'grid', 'load', 'inverter', 'energy',
        'diagnostics', 'charger', 'other',
      ];
      const detailCards = [];
      for (const category of categoryOrder) {
        const entityIds = Array.isArray(groups[category]) ? groups[category] : [];
        const visible = entityIds.filter((entityId) =>
          !canonical.has(entityId) && !!(hass.states || {})[entityId]
        );
        if (!visible.length) continue;
        detailCards.push({
          type: 'entities',
          title: categoryLabels[category] || category,
          show_header_toggle: false,
          entities: visible,
        });
      }
      if (detailCards.length === 1) {
        right.push(detailCards[0]);
      } else if (detailCards.length > 1) {
        right.push({ type: 'vertical-stack', cards: detailCards });
      }
    }

    // --- Left Column: Battery Health (requires button-card) ---
    if (hasButton && hasE('battery_health')) {
      left.push(_batteryHealth(e, hass));
    }

    // --- Controls Column: LP Battery Power Chart (48h) ---
    if (hasE('lp_battery_power_forecast')) {
      left.push(_lpBatteryPowerChart(e));
    }

    // --- Controls Column: Combined Energy Chart ---
    if (hasE('solar_power')) {
      left.push(_combinedEnergyChart(e, hasE('home_load'), hasE('battery_level'), hass));
    }

    // --- Center Column: Daily Energy Summary ---
    if (hasE('daily_solar_energy')) {
      const dailyEntities = [
        { entity: e('daily_solar_energy'), name: 'Solar', icon: 'mdi:solar-power' },
        { entity: e('daily_grid_import'), name: 'Grid Import', icon: 'mdi:transmission-tower-import' },
        { entity: e('daily_grid_export'), name: 'Grid Export', icon: 'mdi:transmission-tower-export' },
        { entity: e('daily_battery_charge'), name: 'Battery Charge', icon: 'mdi:battery-charging' },
        { entity: e('daily_battery_discharge'), name: 'Battery Discharge', icon: 'mdi:battery-arrow-down' },
      ];
      if (hasE('daily_load')) {
        dailyEntities.push({ entity: e('daily_load'), name: 'Home Consumption', icon: 'mdi:home-lightning-bolt' });
      }
      center.push({
        type: 'entities',
        title: 'Daily Energy (kWh)',
        show_header_toggle: false,
        entities: dailyEntities,
      });
    }

    // --- Center Column: Daily Cost Tracking ---
    if (hasEntityE('daily_import_cost') || hasE('amber_usage_today_cost')) {
      const costEntities = [];
      if (hasE('amber_usage_today_cost')) {
        costEntities.push({ entity: e('amber_usage_today_cost'), name: 'Amber Metered Cost Today (Partial)', icon: 'mdi:cash-check' });
      }
      if (hasEntityE('daily_import_cost')) {
        costEntities.push({ entity: e('daily_import_cost'), name: 'Estimated Import Cost Today', icon: 'mdi:cash-minus' });
      }
      if (hasEntityE('daily_export_earnings')) {
        costEntities.push({ entity: e('daily_export_earnings'), name: 'Estimated Export Earnings Today', icon: 'mdi:cash-plus' });
      }
      if (hasEntityE('daily_net_cost')) {
        costEntities.push({ entity: e('daily_net_cost'), name: 'Estimated Net Cost Today (incl. supply)', icon: 'mdi:cash' });
        const creditAttrs = hass.states[e('daily_net_cost')]?.attributes || {};
        const creditStatus = creditAttrs.zerohero_credit_status;
        if (creditStatus && creditStatus !== 'disabled') {
          costEntities.push({ type: 'attribute', entity: e('daily_net_cost'),
            attribute: creditAttrs.zerohero_credit_result ? 'zerohero_credit_result' : 'zerohero_credit_status',
            name: 'ZeroHero Credit', icon: 'mdi:cash-check' });
        }
      }
      if (hasEntityE('daily_avg_cost_per_kwh')) {
        costEntities.push({ entity: e('daily_avg_cost_per_kwh'), name: 'Avg Cost per kWh (Today)', icon: 'mdi:cash-clock' });
      }
      if (hasEntityE('mtd_avg_cost_per_kwh')) {
        costEntities.push({ entity: e('mtd_avg_cost_per_kwh'), name: 'Avg Cost per kWh (Month)', icon: 'mdi:calendar-month' });
      }
      center.push({
        type: 'entities',
        title: 'Daily Cost Tracking',
        show_header_toggle: false,
        entities: costEntities,
      });
    }

    // --- Left Column: Demand Charge ---
    if (hasE('in_demand_charge_period')) {
      left.push(_demandCharge(e));
    }

    // --- Left Column: AEMO Spike ---
    if (hasE('aemo_price')) {
      left.push(_aemoSpike(e));
    }

    // --- Left Column: Powerwall Local Control (only when paired) ---
    // Gated on the binary_sensor.powerwall_local_paired entity so the card
    // stays hidden until the user completes the pairing flow in the app.
    const powerwallLocalPaired = findEntity('binary_sensor', 'powerwall_local_paired');
    if (powerwallLocalPaired && hass.states[powerwallLocalPaired]?.state === 'on') {
      left.push(_powerwallLocalControl(e, hasE, findEntity));
      const health = _powerwallHealth(hass, findEntity, registryRows);
      if (health) left.push(health);
    }

    // --- Left Column: Provider Pricing ---
    if (hasE('flow_power_price') || hasE('fp_account_pea')) {
      const flowPowerCard = _flowPower(e, hasE);
      if (flowPowerCard) left.push(flowPowerCard);
    }
    if (hasProviderSensor('globird', ['latest_data_status', 'latest_day_cost', 'balance'])) {
      const globirdCard = _globirdProvider(findProviderSensor);
      if (globirdCard) left.push(globirdCard);
    }
    if (hasProviderSensor('covau', ['plan', 'free_import_remaining', 'premium_export_remaining'])) {
      const covauCard = _covauProvider(findProviderSensor);
      if (covauCard) left.push(covauCard);
    }

    // Read-only operating envelope from certified site equipment.  This card
    // deliberately exposes no limit override or bypass control.
    if (hasE('network_export_limit')) {
      left.push(_networkExportEnvelope(e('network_export_limit')));
    }

    // --- Left Column: Missing dependency warnings ---
    if (missing.length > 0) {
      left.push({
        type: 'markdown',
        content:
          '**Note:** Some dashboard cards are hidden because these HACS frontend dependencies were not detected:\n\n' +
          missing.map(c => `- **${c.name}** — search "${c.hacs}" in HACS Frontend`).join('\n') + '\n\n' +
          'Install them via [HACS](https://hacs.xyz/) and refresh your browser.',
      });
    }

    const optionalMissing = requiredCards.filter(c => !loaded[c.element] && c.optional);
    if (optionalMissing.length > 0) {
      left.push({
        type: 'markdown',
        content:
          '**Recommended:** Install these optional HACS cards for additional dashboard cards:\n\n' +
          optionalMissing.map(c => `- **${c.name}** — search "${c.hacs}" in HACS Frontend`).join('\n'),
      });
    }

    // ── Approved board layout (power-sync-dashboard.js) ──
    // Falls back to the classic columns below if the board module can't load.
    if (await _loadPowerSyncBoard(lovelaceResources)) {
      return {
        views: [{
          title: 'Energy Dashboard',
          path: 'energy',
          icon: 'mdi:lightning-bolt',
          type: 'panel',
          cards: [{
            type: 'custom:power-sync-board',
            cards: _boardCards({
              hass, e, has, hasE, hasEntityE, findEntity, findSensor,
              findProviderSensor, hasProviderSensor, findVppSwitches,
              registryRows, forcePowerEntityId, optionalMissing,
              // Only the classic layout draws with button-card.
              missing: missing.filter(c => c.element !== 'button-card'),
            }),
          }],
        }],
      };
    }

    if (hass.user?.is_admin) left.push({ type: 'custom:ps-support-card' });

    // ── Build responsive layout ──
    const columns = [left, center, right].filter(col => col.length > 0);
    let cards;

    if (columns.length <= 1) {
      // Single column — flat list for narrow/simple installs
      cards = left.concat(center, right);
    } else {
      // Viewport-fitting grid via custom layout element
      cards = [{
        type: 'custom:power-sync-layout',
        columns,
      }];
    }

    return {
      views: [{
        title: 'Energy Dashboard',
        path: 'energy',
        icon: 'mdi:lightning-bolt',
        type: 'panel',
        cards,
      }],
    };
  }
}

// ─── Board ───────────────────────────────────────────────────

// Load the board module served next to this file, with the same cache-busting
// version as the registered strategy resource. Returns false (classic layout)
// when it cannot load, e.g. outside a browser.
async function _loadPowerSyncSupport(lovelaceResources = []) {
  if (typeof document === 'undefined') return;
  const resource = lovelaceResources.find(r => String(r?.url || '').includes('power-sync-strategy.js'));
  const query = resource ? String(resource.url).split('?')[1] : '';
  const suffix = query ? `?${query}` : '';
  try {
    // Load Support first so the compatibility module extends the current card.
    await import(`/power_sync/frontend/power-sync-support.js${suffix}`);
    await import(`/power_sync/frontend/power-sync-diagnostics.js${suffix}`);
  } catch (_) { /* Optional support UI must not block the energy dashboard. */ }
}

async function _loadPowerSyncBoard(lovelaceResources = []) {
  if (typeof customElements === 'undefined') return false;
  if (customElements.get('power-sync-board')) return true;
  try {
    const resource = lovelaceResources.find(r => String(r?.url || '').includes('power-sync-strategy.js'));
    const query = resource ? String(resource.url).split('?')[1] : '';
    await import(`/power_sync/frontend/power-sync-dashboard.js${query ? `?${query}` : ''}`);
    return !!customElements.get('power-sync-board');
  } catch (err) {
    console.warn('PowerSync: the dashboard board could not load, using the classic layout', err);
    return false;
  }
}

// Turn a Lovelace entities-card config into native key-value rows.
function _boardKvRows(card) {
  const rows = [];
  for (const item of card?.entities || []) {
    if (typeof item === 'string') { rows.push({ entity: item }); continue; }
    if (!item?.entity) continue;
    if (item.type && item.type !== 'attribute') continue;
    rows.push({ entity: item.entity, name: item.name, attribute: item.type === 'attribute' ? item.attribute : undefined });
  }
  return rows;
}

// One board entry. Entities cards become native key-value cards; anything
// else keeps its existing card inside the new chrome.
function _boardEntry(key, title, card, extra = {}) {
  if (!card) return null;
  if (card.type === 'entities') {
    const rows = _boardKvRows(card);
    if (!rows.length) return null;
    return { key, title, native: 'ps-kv-card', config: { rows }, ...extra };
  }
  return { key, title, card, ...extra };
}

// The approved dashboard: which cards exist and how each is drawn. Card keys
// match PS_DEFAULT_LAYOUT in power-sync-dashboard.js.
function _boardCards(ctx) {
  const {
    hass, e, has, hasE, hasEntityE, findEntity, findSensor, findProviderSensor,
    hasProviderSensor, findVppSwitches, registryRows, forcePowerEntityId, missing, optionalMissing,
  } = ctx;
  const states = hass.states || {};
  const ex = id => (id && states[id] ? id : null);
  const se = name => ex(e(name));
  // PowerSync entity by registry unique_id suffix, then the suggested ID.
  const reg = (domain, suffix) => {
    const row = (registryRows || []).find(r => r.platform === 'power_sync'
      && r.entity_id?.startsWith(`${domain}.`) && !r.disabled_by
      && (r.unique_id === `power_sync_${suffix}` || r.unique_id?.endsWith(`_${suffix}`)));
    return ex(row?.entity_id) || ex(`${domain}.power_sync_${suffix}`);
  };
  const cards = [];
  const add = entry => { if (entry) cards.push(entry); };
  if(hass?.user?.is_admin)add({key:'referrals',title:'Refer friends',card:{type:'custom:power-sync-referrals'}});

  const hasOptimizer = hasE('optimization_status');
  const hasBattery = hasE('battery_level') || hasE('battery_power');
  const hasTesla = !!(findEntity('number', 'backup_reserve') || findEntity('select', 'operation_mode'));

  // Right now and the cards that open the same solar, home, battery and grid detail.
  const powerEntities = {
    soc: se('battery_level'), battery: se('battery_power'), solar: se('solar_power'),
    home: se('home_load'), grid: se('grid_power'),
    importPrice: se('current_import_price'), exportPrice: se('current_export_price'),
    exportEarnings: se('daily_export_earnings'),
    backup: se('backup_time_remaining'), energyLeft: se('energy_left'), capacity: se('total_pack_energy'),
    mode: se('battery_mode'), monitoring: reg('switch', 'monitoring_mode'),
    optimizer: reg('switch', 'optimization_enabled'), dailySolar: se('daily_solar_energy'),
    strings: _solarStringEntities(e, states, findSensor, findEntity, registryRows),
  };
  if (hasEntityE('battery_level') || hasEntityE('solar_power') || hasEntityE('grid_power')) {
    add({
      key: 'now', title: 'Right now', size: 'wide', native: 'ps-now-card',
      config: { entities: powerEntities },
    });
  }

  if (hasOptimizer) {
    add({
      key: 'plan', title: 'Optimiser plan', size: 'wide', native: 'ps-plan-card', refresh: true,
      meta: 'Last 12 hours measured, then the next 24 hours planned',
      config: { entities: {
        // Solar lets measured history show solar charging, not grid charging.
        soc: se('battery_level'), battery: se('battery_power'), grid: se('grid_power'),
        solar: se('solar_power'), ev: se('ev_power'), mode: se('battery_mode'),
        importPrice: se('current_import_price'), exportPrice: se('current_export_price'),
        exportEarnings: se('daily_export_earnings'),
      } },
    });
  }

  if (states[e('amber_override')]) {
    add(_boardEntry('controls', 'Battery controls', _amberBatteryControls(e, findEntity, hass)));
  } else if (hasBattery) {
    add({
      key: 'controls', title: 'Battery controls', native: 'ps-controls-card',
      config: { advanced: !!reg('binary_sensor', 'powerwall_local_paired'), entities: {
        mode: se('battery_mode'), chargeDuration: ex('select.power_sync_force_charge_duration'),
        forcePower: ex(forcePowerEntityId) || ex('number.power_sync_force_power_kw'),
        customDischarge: ex('number.power_sync_force_discharge_custom_duration'),
        dischargeDuration: ex('select.power_sync_force_discharge_duration'),
        monitoring: reg('switch', 'monitoring_mode'),
      } },
    });
  }

  if (hasEntityE('solar_power')) {
    add({ key: 'scene', title: 'Energy flow', meta: 'Live', card: _teslaStyleFlow(e, hass, findSensor) });
  }

  if (hasOptimizer) {
    add({ key: 'ai', title: 'Plan explanation', card: _aiPlanExplanation(), ownHeader: true });
  }

  if (hasE('tariff_schedule')) {
    const attrs = states[e('tariff_schedule')]?.attributes || {};
    const plan = [attrs.utility, attrs.plan_name].filter(Boolean).join(' ');
    add({
      key: 'tariff', title: 'Tariff today', meta: plan || undefined, native: 'ps-tariff-card',
      config: { entities: { tariff: e('tariff_schedule'), exportEarnings: se('daily_export_earnings') } },
    });
  }

  if (hasE('daily_solar_energy') || hasEntityE('daily_import_cost') || hasE('daily_grid_import')) {
    add({
      key: 'today', title: 'Today so far', native: 'ps-today-card',
      config: { detail: powerEntities, entities: {
        importCost: se('daily_import_cost'), exportEarnings: se('daily_export_earnings'),
        avgCost: se('daily_avg_cost_per_kwh'), mtdAvgCost: se('mtd_avg_cost_per_kwh'),
        netCost: se('daily_net_cost'), load: se('daily_load'),
        batteryCharge: se('daily_battery_charge'), batteryDischarge: se('daily_battery_discharge'),
        gridImport: se('daily_grid_import'), gridExport: se('daily_grid_export'), solar: se('daily_solar_energy'),
        evCharge: se('ev_energy_today'),
      },
      extraRows: [
        { entity: se('amber_usage_today_cost'), name: 'Amber metered cost (partial)' },
        ...(['', 'disabled', undefined].includes(states[e('daily_net_cost')]?.attributes?.zerohero_credit_status)
          ? []
          : [{ entity: e('daily_net_cost'),
            attribute: states[e('daily_net_cost')]?.attributes?.zerohero_credit_result ? 'zerohero_credit_result' : 'zerohero_credit_status',
            name: 'ZeroHero credit' }]),
      ].filter(r => r.entity) },
    });
  }

  add({ key: 'ev', title: 'Car charging', card: _evPanel(), ownHeader: true });

  if (hass.user?.is_admin) add({ key: 'support', title: 'Support', native: 'ps-support-card', ownHeader: true });

  if (hasTesla) {
    const vpp = findVppSwitches().map(entity => ({ kind: 'switch', entity }));
    add({
      key: 'pwset', title: 'Powerwall settings', native: 'ps-settings-card',
      config: { rows: [
        { kind: 'select', entity: findEntity('select', 'operation_mode'), label: 'Operation mode',
          labels: { self_consumption: 'Self consumption', autonomous: 'Autonomous', backup: 'Backup' } },
        { kind: 'select', entity: findEntity('select', 'grid_export_rule'), label: 'Grid export',
          labels: { never: 'Never', pv_only: 'Solar only', battery_ok: 'Battery OK' } },
        { kind: 'select', entity: findEntity('select', 'tesla_control_method'), label: 'Battery control method' },
        { kind: 'number', entity: findEntity('number', 'backup_reserve'), label: 'Backup reserve', help: 'Kept for outages' },
        { kind: 'number', entity: findEntity('number', 'off_grid_ev_reserve'), label: 'Off-grid car reserve', help: 'Battery kept back from the car during an outage' },
        { kind: 'switch', entity: findEntity('switch', 'grid_charging'), label: 'Powerwall grid charging', help: 'Tesla’s own charge-from-grid setting. Smart Optimization has its own grid charging control.' },
        { kind: 'switch', entity: findEntity('switch', 'storm_watch'), label: 'Storm Watch', help: 'Charges ahead of severe weather alerts' },
        { kind: 'switch', entity: findEntity('switch', 'on_grid_solar_curtailment'), label: 'On-grid solar curtailment', help: 'Lets solar reduce output while connected' },
        ...vpp,
      ].filter(r => r.entity) },
    });
  }

  if (hasOptimizer) {
    // One status line, then Smart Optimization and Monitoring, one battery
    // goal (Profit Max and Cost Neutral are exclusive), then fine tuning.
    const optEntities = {
      enabled: reg('switch', 'optimization_enabled'), monitoring: reg('switch', 'monitoring_mode'),
      profitMax: reg('switch', 'profit_max_mode'), costNeutral: reg('switch', 'cost_neutral'),
      chargeByTime: reg('switch', 'charge_by_time'),
    };
    add({
      key: 'optset', title: 'Optimiser settings', native: 'ps-optimizer-card',
      config: { entities: optEntities, rows: [
        { group: 'main', kind: 'switch', entity: optEntities.enabled, label: 'Smart Optimization', editor: 'optimizer', tariffUnit: _priceMeta(hass, e('current_import_price')).minorPriceUnit, help: 'Plans the battery around prices and forecasts' },
        { group: 'main', kind: 'switch', entity: optEntities.monitoring, label: 'Monitoring only', help: 'Plans and reports without sending battery commands' },
        { group: 'goal', kind: 'link', entity: optEntities.costNeutral, label: 'Daily supply charge', editor: 'cost_neutral', help: 'Counted in the Cost Neutral target' },
        { group: 'goal', kind: 'switch', entity: optEntities.chargeByTime, label: 'Charge by time', editor: 'charge_by_time', help: 'Reaches a target charge by a set time, whatever the goal' },
        { group: 'tuning', kind: 'switch', entity: reg('switch', 'optimization_auto_apply_reserve'), label: 'Apply recommended reserve', editor: 'reserve', help: 'Sets the export floor from the forecast' },
        { group: 'tuning', kind: 'switch', entity: reg('switch', 'optimization_disable_idle'), label: 'Disable idle', help: 'Uses the battery instead of holding it' },
        { group: 'tuning', kind: 'switch', entity: reg('switch', 'controlled_calibration'), label: 'Controlled calibration', help: 'Plans a Powerwall calibration request around cheap prices' },
        { group: 'tuning', kind: 'switch', entity: reg('switch', 'optimization_spread_export'), label: 'Spread export', help: 'Exports across more intervals at lower power' },
        { group: 'tuning', kind: 'switch', entity: reg('switch', 'optimization_spread_import'), label: 'Spread import', help: 'Charges across more intervals at lower power' },
        { group: 'tuning', kind: 'switch', entity: reg('switch', 'amber_forecast_confidence'), label: 'Amber forecast confidence', help: 'Amber often forecasts export spikes that never happen. When on, the plan relies on them less and exports at good prices now. It can occasionally miss a real later spike.' },
        { group: 'tuning', kind: 'switch', entity: reg('switch', 'away_mode'), label: 'Away mode', help: 'Plans for a lower home load while you’re away' },
        { group: 'updates', kind: 'switch', entity: reg('switch', 'auto_update'), label: 'Auto update', editor: 'auto_update', help: 'Installs PowerSync updates automatically' },
      ].filter(r => r.entity) },
    });
  }

  if (hasE('current_import_price')) {
    add({
      key: 'prices', title: 'Prices today', native: 'ps-prices-card',
      config: { entities: { importPrice: e('current_import_price'), exportPrice: se('current_export_price') } },
    });
  }

  // The hit-rate state stays unknown until a forecast spike settles; the
  // card itself explains that it is still collecting, so gate on existence.
  if (hasEntityE('amber_forecast_accuracy')) {
    add({
      key: 'fcacc', title: 'Amber forecast accuracy', meta: 'Export price spikes, last 7 days', native: 'ps-forecast-accuracy-card',
      config: { entities: {
        accuracy: e('amber_forecast_accuracy'), confidence: reg('switch', 'amber_forecast_confidence'),
      } },
    });
  }

  if (hasEntityE('home_load') || hasEntityE('solar_power')) {
    add({
      key: 'energy', title: 'Energy since midnight', meta: 'kW', native: 'ps-energy-card',
      config: { detail: powerEntities, entities: { home: se('home_load'), battery: se('battery_power'), grid: se('grid_power'), solar: se('solar_power') } },
    });
  }

  if (hasOptimizer) {
    add({ key: 'bp48', title: 'Planned battery power', meta: 'Next 48 hours, kW', native: 'ps-battery-plan-card', config: {} });
  }

  // The load totals live in this card; there is no separate Load forecast card.
  if (hasOptimizer || hasE('load_forecast_today_remaining') || hasE('load_forecast_tomorrow')) {
    add({
      key: 'sl48', title: 'Solar and load forecast', meta: 'Next 48 hours, kW', native: 'ps-solar-load-card',
      config: { entities: {
        solar: se('solar_power'),
        todayRemaining: se('load_forecast_today_remaining'), tomorrow: se('load_forecast_tomorrow'),
        away: reg('switch', 'away_mode'),
      } },
    });
  }

  if (hasE('battery_health')) {
    add({ key: 'health', title: 'Battery health', card: _batteryHealth(e, hass), ownHeader: true });
  }

  if (hasTesla) {
    const rows = [
      { entity: se('grid_status'), name: 'Grid', ok: ['on', 'SystemGridConnected', 'connected', 'Connected'] },
      { entity: findEntity('binary_sensor', 'storm_watch_active'), name: 'Storm Watch active' },
      { entity: findEntity('binary_sensor', 'grid_services_active'), name: 'Grid services active' },
      { entity: findEntity('binary_sensor', 'calibration_active'), name: 'Calibration running' },
      { entity: findEntity('binary_sensor', 'permission_to_operate'), name: 'Permission to operate' },
      { entity: findEntity('binary_sensor', 'manual_export_override'), name: 'Manual export override', warn: ['on'] },
      { entity: se('backup_time_remaining'), name: 'Backup time' },
      { entity: se('energy_left'), name: 'Energy available' },
      { entity: se('total_pack_energy'), name: 'Pack capacity' },
      { entity: se('grid_services_power'), name: 'Grid services power' },
      { entity: se('firmware'), name: 'Firmware', text: true },
    ].filter(r => r.entity);
    if (rows.length) add({ key: 'status', title: 'Powerwall status', native: 'ps-kv-card', config: { rows } });
  }

  {
    const rows = [
      ['lifetime_solar_energy', 'Solar generated'], ['lifetime_home_consumption', 'Home used'],
      ['lifetime_grid_import', 'Grid imported'], ['lifetime_grid_export', 'Grid exported'],
      ['lifetime_battery_charged', 'Battery charged'], ['lifetime_battery_discharged', 'Battery discharged'],
    ].filter(([n]) => hasE(n)).map(([n, name]) => ({ entity: e(n), name }));
    if (rows.length) add({ key: 'lifetime', title: 'Lifetime energy', native: 'ps-kv-card', config: { rows } });
  }

  const paired = findEntity('binary_sensor', 'powerwall_local_paired');
  if (paired && states[paired]?.state === 'on') {
    add({ key: 'local', title: 'Powerwall local control', card: _powerwallLocalControl(e, hasE, findEntity) });
    add(_boardEntry('packs', 'Powerwalls', _powerwallHealth(hass, findEntity, registryRows)));
  }

  const hasDC = hasE('solar_curtailment');
  const hasAC = hasE('inverter_status');
  if (hasDC || hasAC) add({ key: 'curtail', title: 'Solar curtailment', native: 'ps-curtailment-card',
    config: { entities: { dc: hasDC ? e('solar_curtailment') : null, inverter: hasAC ? e('inverter_status') : null } } });
  if (hasAC) add({ key: 'acinv', title: 'AC inverter', native: 'ps-inverter-controls-card',
    config: { entities: { inverter: e('inverter_status') } } });
  add(_boardEntry('pv', 'Solar strings', _pvStringSensors(e, hass, findSensor)));

  if (hasE('in_demand_charge_period')) add(_boardEntry('demand', 'Demand charge', _demandCharge(e)));
  if (hasE('aemo_price')) add(_boardEntry('aemo', 'AEMO spike monitor', _aemoSpike(e)));
  if (hasE('flow_power_price') || hasE('fp_account_pea')) add(_boardEntry('flow', 'Flow Power pricing', _flowPower(e, hasE)));
  if (hasProviderSensor('globird', ['latest_data_status', 'latest_day_cost', 'balance'])) {
    add(_boardEntry('globird', 'GloBird', _globirdProvider(findProviderSensor)));
  }
  if (hasProviderSensor('covau', ['plan', 'free_import_remaining', 'premium_export_remaining'])) {
    add(_boardEntry('covau', 'CovaU', _covauProvider(findProviderSensor)));
  }
  if (hasE('network_export_limit')) add(_boardEntry('envelope', 'Grid export limit', _networkExportEnvelope(e('network_export_limit'))));

  // Upstream battery integration details, one card per category.
  if (hasE('battery_integration_details')) {
    const attrs = states[e('battery_integration_details')]?.attributes || {};
    const groups = attrs.groups || {};
    const canonical = new Set(Object.values(attrs.canonical_entities || {}));
    const labels = {
      battery: 'Battery details', solar: 'Solar strings and MPPT', grid: 'Grid and phases',
      load: 'Home and loads', inverter: 'Inverter and backup', energy: 'Energy totals',
      diagnostics: 'Temperature, health and status', charger: 'Chargers', other: 'More system details',
    };
    for (const category of Object.keys(labels)) {
      const ids = Array.isArray(groups[category]) ? groups[category] : [];
      const rows = ids.filter(id => !canonical.has(id) && states[id]).map(entity => ({ entity }));
      if (rows.length) add({ key: `details-${category}`, title: labels[category], native: 'ps-kv-card', config: { rows } });
    }
  }

  if (missing.length || optionalMissing.length) {
    add({
      key: 'hacs', title: 'Missing frontend cards', native: 'ps-missing-cards',
      config: { missing: missing.map(c => ({ name: c.name, hacs: c.hacs })), optional: optionalMissing.map(c => ({ name: c.name, hacs: c.hacs })) },
    });
  }

  return cards;
}

// ─── Helpers ─────────────────────────────────────────────────

function _hassCurrency(hass) {
  return (hass?.config?.currency || 'AUD').toUpperCase();
}

function _minorCurrencyUnit(currency) {
  const code = (currency || 'AUD').toUpperCase();
  if (code === 'GBP') return 'p';
  if (code === 'EUR') return 'ct';
  if (code === 'SEK') return 'öre';
  return 'c';
}

function _currencyFromUnit(unit) {
  const match = String(unit || '').match(/^([A-Z]{3})(?:\/|$)/);
  return match ? match[1] : null;
}

function _priceMeta(hass, entityId) {
  const attrs = hass?.states?.[entityId]?.attributes || {};
  const currency = (attrs.currency || _currencyFromUnit(attrs.unit_of_measurement) || _hassCurrency(hass)).toUpperCase();
  const requestedDisplayCurrency = String(attrs.display_currency || currency).toUpperCase();
  // Backend values are never converted. A mismatched label must remain native.
  const displayCurrency = requestedDisplayCurrency === currency ? requestedDisplayCurrency : currency;
  return {
    currency,
    displayCurrency,
    priceUnit: attrs.price_unit || `${currency}/kWh`,
    minorPriceUnit: attrs.minor_price_unit || `${_minorCurrencyUnit(currency)}/kWh`,
    minorUnit: _minorCurrencyUnit(currency),
  };
}

// ─── Section Builders ────────────────────────────────────────

function _optimizationPlan(e) {
  return {
    type: 'custom:power-sync-optimization-plan',
    optimizationPath: 'power_sync/optimization',
    statusEntity: e('optimization_status'),
    forceChargeEntity: e('optimization_force_charge_windows'),
    forceDischargeEntity: e('optimization_force_discharge_windows'),
    importPriceEntity: e('lp_import_price_forecast'),
    exportPriceEntity: e('lp_export_price_forecast'),
  };
}

function _aiPlanExplanation() {
  return {
    type: 'custom:power-sync-ai-plan-explanation',
    optimizationPath: 'power_sync/optimization',
    summaryPath: 'power_sync/optimization/ai_summary',
  };
}

function _evPanel() {
  return {
    type: 'custom:power-sync-ev-panel',
  };
}

function _svgArcGaugeCard({
  entityId,
  label,
  unit,
  min,
  max,
  thresholds,
  multiplier = 1,
  decimals = 1,
  pricePrecision = false,
  showPriceSource = false,
}) {
  // thresholds: { green, yellow, red } in display units (after multiplier).
  // Color picked is the one whose threshold is the highest <= displayed value.
  return {
    type: 'custom:button-card',
    entity: entityId,
    show_icon: false,
    show_state: false,
    show_name: false,
    show_label: false,
    custom_fields: {
      gauge: `[[[
        const raw = parseFloat(entity?.state);
        if (isNaN(raw)) {
          return '<div style="text-align:center;padding-top:30px;color:#888;">—</div>';
        }
        const value = raw * ${multiplier};
        const min = ${min}, max = ${max};
        const pct = Math.max(0, Math.min(1, (value - min) / (max - min)));
        const t = ${JSON.stringify(thresholds)};
        const stops = [['#f44336', t.red], ['#ff9800', t.yellow], ['#4caf50', t.green]]
          .filter(([_, th]) => th !== undefined && value >= th)
          .sort((a, b) => b[1] - a[1]);
        const color = stops.length > 0 ? stops[0][0] : '#9e9e9e';
        const r = 50;
        const circ = Math.PI * r;
        const fill = pct * circ;
        const decimals = ${decimals};
        const display = ${pricePrecision ? 'value.toFixed(2)' : 'Math.abs(value) >= 100 ? value.toFixed(0) : value.toFixed(decimals)'};
        let sourceLabel = '';
        if (${showPriceSource ? 'true' : 'false'}) {
          const attrs = entity?.attributes || {};
          const sourceKey = String(attrs.price_source || '')
            .toLowerCase()
            .replace(/[^a-z0-9_]+/g, '_')
            .replace(/^_+|_+$/g, '');
          const sourceLabels = {
            kwatch: 'KWatch',
            flow_power_kwatch: 'KWatch',
            flow_power_kwatch_fallback_aemo: 'AEMO fallback',
            aemo: 'AEMO',
            aemo_api: 'AEMO',
            aemo_sensor: 'AEMO',
            amber: 'Amber',
            amber_api: 'Amber',
            amber_stored: 'Amber',
            tariff_schedule: 'Tariff schedule',
          };
          sourceLabel = sourceLabels[sourceKey] || sourceKey
            .split('_')
            .filter(Boolean)
            .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
            .join(' ');
          if (attrs.using_price_fallback && sourceLabel && !sourceLabel.toLowerCase().includes('fallback')) {
            sourceLabel += ' fallback';
          }
        }
        const sourceHtml = sourceLabel
          ? '<div style="font-size:0.68em;color:var(--secondary-text-color);margin-top:-7px;">' + sourceLabel + '</div>'
          : '';
        return \`
          <div style="display:flex;flex-direction:column;align-items:center;">
            <div style="font-size:0.85em;color:var(--secondary-text-color);margin-bottom:2px;">${label}</div>
            <svg viewBox="0 0 120 75" style="width:100%;max-width:140px;">
              <path d="M 10,60 A 50,50 0 0,1 110,60" fill="none" stroke="var(--divider-color, #444)" stroke-width="10" stroke-linecap="round"/>
              <path d="M 10,60 A 50,50 0 0,1 110,60" fill="none" stroke="\${color}" stroke-width="10" stroke-linecap="round" stroke-dasharray="\${fill} \${circ}"/>
              <text x="60" y="54" text-anchor="middle" font-size="20" font-weight="600" fill="var(--primary-text-color)">\${display}</text>
              <text x="60" y="68" text-anchor="middle" font-size="9" fill="var(--secondary-text-color)">${unit}</text>
            </svg>
            \${sourceHtml}
          </div>
        \`;
      ]]]`,
    },
    styles: {
      card: [
        { 'border-radius': '12px' },
        { padding: '8px' },
        { height: '110px' },
      ],
      grid: [
        { 'grid-template-areas': '"gauge"' },
      ],
      custom_fields: {
        gauge: [
          { 'grid-area': 'gauge' },
          { 'align-self': 'center' },
        ],
      },
    },
  };
}

function _priceGauges(e, hass) {
  const importMeta = _priceMeta(hass, e('current_import_price'));
  const exportMeta = _priceMeta(hass, e('current_export_price'));
  return {
    type: 'horizontal-stack',
    cards: [
      _svgArcGaugeCard({
        entityId: e('current_import_price'),
        label: 'Import Price',
        unit: importMeta.minorPriceUnit,
        min: 0,
        max: 60,
        thresholds: { green: 0, yellow: 25, red: 40 },
        multiplier: 100,
        pricePrecision: true,
        showPriceSource: true,
      }),
      _svgArcGaugeCard({
        entityId: e('current_export_price'),
        label: 'Export Price',
        unit: exportMeta.minorPriceUnit,
        min: -10,
        max: 30,
        thresholds: { green: 5, yellow: 0, red: -10 },
        multiplier: 100,
        pricePrecision: true,
      }),
      _svgArcGaugeCard({
        entityId: e('battery_level'),
        label: 'Battery',
        unit: '%',
        min: 0,
        max: 100,
        thresholds: { green: 60, yellow: 30, red: 0 },
        decimals: 0,
      }),
    ],
  };
}

function _batteryControls(hass, forcePowerEntityId = null) {
  const batteryModeEntity = 'sensor.power_sync_battery_mode';
  const activeModeName = (mode, label, durationEntity = null, durationFallback = '30') => `[[[
    const modeState = states['${batteryModeEntity}'];
    if (!modeState || modeState.state !== '${mode}') {
      ${durationEntity ? `const selected = states['${durationEntity}']?.state ?? '${durationFallback}'; return '${label} ' + selected + ' min';` : `return '${label}';`}
    }
    if (modeState.attributes?.command_status === 'restore_pending') return 'Restoring…';
    if (modeState.attributes?.command_status === 'pending') return 'Starting ${label.toLowerCase()}…';
    const remaining = Number(modeState.attributes?.remaining_minutes);
    if (Number.isFinite(remaining)) return '${label} ' + Math.max(0, Math.ceil(remaining)) + ' min';
    return '${label} active';
  ]]]`;
  const durationName = (entity, label, fallback = '30') => `[[[
    const selected = states['${entity}']?.state ?? '${fallback}';
    return '${label} ' + selected + ' min';
  ]]]`;
  const modeAwareChipStyle = (base, mode, colorName, fallbackRgb) => ({
    ...base,
    card: [
      ...base.card,
      { background: `[[[ const active = states['${batteryModeEntity}']?.state === '${mode}'; return active ? 'rgba(var(--rgb-${colorName}-color, ${fallbackRgb}), 0.24)' : 'rgba(var(--rgb-${colorName}-color, ${fallbackRgb}), 0.1)'; ]]]` },
      { border: `[[[ const active = states['${batteryModeEntity}']?.state === '${mode}'; return active ? '1px solid rgba(var(--rgb-${colorName}-color, ${fallbackRgb}), 0.6)' : '1px solid transparent'; ]]]` },
      { 'box-shadow': `[[[ const active = states['${batteryModeEntity}']?.state === '${mode}'; return active ? '0 0 0 1px rgba(var(--rgb-${colorName}-color, ${fallbackRgb}), 0.16), 0 0 16px rgba(var(--rgb-${colorName}-color, ${fallbackRgb}), 0.2)' : 'none'; ]]]` },
    ],
  });
  const chipStyle = (bg) => ({
    card: [
      { height: '36px' },
      { 'border-radius': '18px' },
      { padding: '0px 12px' },
      { background: bg },
      { border: '1px solid transparent' },
      { 'box-shadow': 'none' },
    ],
    grid: [
      { 'grid-template-areas': '"i n"' },
      { 'grid-template-columns': '20px 1fr' },
      { 'align-items': 'center' },
      { padding: '2px 2px' },
    ],
    icon: [
      { 'grid-area': 'i' },
      { 'justify-self': 'start' },
      { width: '24px' },
      { height: '24px' },
      { color: 'var(--green-color, #4CAF50)' },
    ],
    name: [
      { 'grid-area': 'n' },
      { 'font-size': '14px' },
      { 'padding-left': '12px' },
      { 'font-weight': '600' },
    ],
  });

  const blueChip = chipStyle('rgba(var(--rgb-blue-color, 33, 150, 243), 0.1)');
  const orangeChip = chipStyle('rgba(var(--rgb-orange-color, 255, 152, 0), 0.1)');
  const greenChip = chipStyle('rgba(var(--rgb-green-color, 76, 175, 80), 0.1)');
  const compactDurationChip = (base) => ({
    ...base,
    name: [
      ...base.name,
      { 'font-size': '12px' },
      { 'line-height': '14px' },
      { 'white-space': 'normal' },
    ],
  });
  const forceChargeChip = modeAwareChipStyle(blueChip, 'force_charge', 'blue', '33, 150, 243');
  const forceDischargeChip = modeAwareChipStyle(orangeChip, 'force_discharge', 'orange', '255, 152, 0');
  const holdSocChip = modeAwareChipStyle(blueChip, 'hold_soc', 'blue', '33, 150, 243');
  const selfConsumptionChip = modeAwareChipStyle(greenChip, 'self_consumption', 'green', '76, 175, 80');
  const chargeDurationChip = compactDurationChip(blueChip);
  const sharedDischargeDurationChip = compactDurationChip(orangeChip);

  const forcePowerEntity = forcePowerEntityId || 'number.power_sync_force_power_kw';
  const hasForcePower = !!hass?.states[forcePowerEntity];
  const isPairedTesla = hass?.states['binary_sensor.power_sync_powerwall_local_paired']?.state === 'on';
  const customDischargeDuration = 'number.power_sync_force_discharge_custom_duration';

  return {
    type: 'vertical-stack',
    cards: [
      ...(hass?.states[customDischargeDuration]
        ? [{ type: 'entities', entities: [{ entity: customDischargeDuration, name: 'Custom charge/discharge time (minutes)' }] }]
        : []),
      ...(hass?.states['select.power_sync_hold_self_duration']
        ? [{ type: 'tile', entity: 'select.power_sync_hold_self_duration', name: 'Hold / Self Consumption Duration' }]
        : []),
      { type: 'custom:power-sync-until-controls', power_entity: forcePowerEntity },
      // Power slider — only shown when the ForcePowerNumber entity exists.
      // Tile card with numeric-input feature gives a clean inline slider.
      // 0 kW = auto (uses inverter rated/BMS max at dispatch).
      ...(hasForcePower ? [{
        type: 'tile',
        entity: forcePowerEntity,
        name: 'Force Power (0 = Max)',
        icon: 'mdi:lightning-bolt',
        features: [{ type: 'numeric-input', mode: 'slider' }],
        card_mod: {
          style: `
            ha-card {
              background: rgba(0, 180, 220, 0.07) !important;
              border: 1px solid rgba(0, 180, 220, 0.18) !important;
              border-radius: 12px !important;
              box-shadow: none !important;
              --tile-color: rgb(0, 180, 220);
            }
          `,
        },
      }, ...(isPairedTesla ? [{ type: 'markdown', content: 'Discharge kW targets grid export, up to the gateway battery limit. Battery output also supplies your home.' }] : [])] : []),
      {
        square: false,
        type: 'grid',
        columns: 2,
        cards: [
          {
            type: 'custom:button-card',
            entity: 'select.power_sync_force_charge_duration',
            show_name: true,
            show_icon: true,
            icon: 'mdi:timer-outline',
            name: durationName('select.power_sync_force_charge_duration', 'Charge timer'),
            styles: chargeDurationChip,
            tap_action: { action: 'more-info' },
          },
          {
            type: 'custom:button-card',
            entity: batteryModeEntity,
            triggers_update: [batteryModeEntity],
            name: activeModeName('force_charge', 'Charge'),
            icon: 'mdi:battery-charging',
            styles: forceChargeChip,
            tap_action: {
              action: 'call-service',
              service: 'power_sync.force_charge',
              data: {
                duration: "[[[ const custom = states['select.power_sync_force_discharge_duration']?.state === 'Custom'; return custom ? states['number.power_sync_force_discharge_custom_duration']?.state : (states['select.power_sync_force_charge_duration']?.state ?? '30'); ]]]",
                power_w: `[[[ const kw = parseFloat(states['${forcePowerEntity}']?.state) || 0; return kw > 0 ? Math.round(kw * 1000) : undefined; ]]]`,
              },
              confirmation: {
                text: `[[[ const kw = parseFloat(states['${forcePowerEntity}']?.state) || 0; const custom = states['select.power_sync_force_discharge_duration']?.state === 'Custom'; const dur = custom ? states['number.power_sync_force_discharge_custom_duration']?.state : (states['select.power_sync_force_charge_duration']?.state ?? '30'); return 'Force charge for ' + dur + ' min' + (kw > 0 ? ' at ' + kw.toFixed(1) + ' kW' : ' at max power') + '?'; ]]]`,
              },
            },
          },
          {
            type: 'custom:button-card',
            entity: 'select.power_sync_force_discharge_duration',
            show_name: true,
            show_icon: true,
            icon: 'mdi:timer-outline',
            name: durationName('select.power_sync_force_discharge_duration', 'Discharge / Custom charge'),
            styles: sharedDischargeDurationChip,
            tap_action: { action: 'more-info' },
          },
          {
            type: 'custom:button-card',
            entity: batteryModeEntity,
            triggers_update: [batteryModeEntity],
            name: activeModeName('force_discharge', 'Discharge'),
            icon: 'mdi:battery-arrow-down',
            styles: {
              ...forceDischargeChip,
              name: [
                { 'grid-area': 'n' },
                { 'font-size': '12px' },
                { 'padding-left': '12px' },
                { 'font-weight': '600' },
              ],
            },
            tap_action: {
              action: 'call-service',
              service: 'power_sync.force_discharge',
              data: {
                duration: "[[[ return (states['select.power_sync_force_discharge_duration'] ? states['select.power_sync_force_discharge_duration'].state : '30'); ]]]",
                power_w: `[[[ const kw = parseFloat(states['${forcePowerEntity}']?.state) || 0; return kw > 0 ? Math.round(kw * 1000) : undefined; ]]]`,
              },
              confirmation: {
                text: `[[[ const kw = parseFloat(states['${forcePowerEntity}']?.state) || 0; let dur = states['select.power_sync_force_discharge_duration']?.state ?? '30'; if (dur === 'Custom') dur = states['number.power_sync_force_discharge_custom_duration']?.state ?? '30'; return 'Force discharge for ' + dur + ' min' + (kw > 0 ? ' at ' + kw.toFixed(1) + ' kW' : ' at max power') + '?'; ]]]`,
              },
            },
          },
        ],
      },
      {
        type: 'custom:button-card',
        entity: batteryModeEntity,
        triggers_update: [batteryModeEntity],
        name: activeModeName('self_consumption', 'Self Consumption', 'select.power_sync_hold_self_duration'),
        icon: 'mdi:home-battery',
        styles: {
          ...selfConsumptionChip,
          card: [
            { height: '40px' },
            { 'border-radius': '18px' },
            { padding: '4px 12px' },
            { background: `[[[ const active = states['${batteryModeEntity}']?.state === 'self_consumption'; return active ? 'rgba(var(--rgb-green-color, 76, 175, 80), 0.24)' : 'rgba(var(--rgb-green-color, 76, 175, 80), 0.1)'; ]]]` },
            { border: `[[[ const active = states['${batteryModeEntity}']?.state === 'self_consumption'; return active ? '1px solid rgba(var(--rgb-green-color, 76, 175, 80), 0.6)' : '1px solid transparent'; ]]]` },
            { 'box-shadow': `[[[ const active = states['${batteryModeEntity}']?.state === 'self_consumption'; return active ? '0 0 0 1px rgba(var(--rgb-green-color, 76, 175, 80), 0.16), 0 0 16px rgba(var(--rgb-green-color, 76, 175, 80), 0.2)' : 'none'; ]]]` },
          ],
          grid: [
            { 'grid-template-areas': '"i n"' },
            { 'grid-template-columns': '24px 1fr' },
          ],
          icon: [
            { 'grid-area': 'i' },
            { width: '24px' },
            { color: 'var(--green-color, #4CAF50)' },
          ],
          name: [
            { 'grid-area': 'n' },
            { 'text-align': 'left' },
            { 'padding-left': '8px' },
            { 'font-weight': '600' },
            { 'font-size': '14px' },
          ],
        },
        tap_action: {
          action: 'call-service',
          service: 'power_sync.set_self_consumption',
          data: {
            duration: "[[[ return (states['select.power_sync_hold_self_duration'] ? states['select.power_sync_hold_self_duration'].state : '30'); ]]]",
          },
          confirmation: {
            text: "[[[ const dur = states['select.power_sync_hold_self_duration']?.state ?? '30'; return 'Set battery to self-consumption mode for ' + dur + ' min?'; ]]]",
          },
        },
      },
      {
        square: false,
        type: 'grid',
        columns: 2,
        cards: [
          {
            type: 'custom:button-card',
            entity: batteryModeEntity,
            triggers_update: [batteryModeEntity],
            name: activeModeName('hold_soc', 'Hold SoC', 'select.power_sync_hold_self_duration'),
            icon: 'mdi:battery-lock',
            styles: {
              ...holdSocChip,
              card: [
                { height: '40px' },
                { 'border-radius': '18px' },
                { padding: '4px 12px' },
                { background: `[[[ const active = states['${batteryModeEntity}']?.state === 'hold_soc'; return active ? 'rgba(var(--rgb-blue-color, 33, 150, 243), 0.24)' : 'rgba(var(--rgb-blue-color, 33, 150, 243), 0.1)'; ]]]` },
                { border: `[[[ const active = states['${batteryModeEntity}']?.state === 'hold_soc'; return active ? '1px solid rgba(var(--rgb-blue-color, 33, 150, 243), 0.6)' : '1px solid transparent'; ]]]` },
                { 'box-shadow': `[[[ const active = states['${batteryModeEntity}']?.state === 'hold_soc'; return active ? '0 0 0 1px rgba(var(--rgb-blue-color, 33, 150, 243), 0.16), 0 0 16px rgba(var(--rgb-blue-color, 33, 150, 243), 0.2)' : 'none'; ]]]` },
              ],
              grid: [
                { 'grid-template-areas': '"i n"' },
                { 'grid-template-columns': '24px 1fr' },
              ],
              icon: [
                { 'grid-area': 'i' },
                { width: '24px' },
                { color: 'var(--blue-color, #2196F3)' },
              ],
              name: [
                { 'grid-area': 'n' },
                { 'text-align': 'left' },
                { 'padding-left': '8px' },
                { 'font-weight': '600' },
              ],
            },
            tap_action: {
              action: 'call-service',
              service: 'power_sync.hold_battery_soc',
              data: {
                duration: "[[[ return (states['select.power_sync_hold_self_duration'] ? states['select.power_sync_hold_self_duration'].state : '30'); ]]]",
              },
              confirmation: {
                text: "[[[ const dur = states['select.power_sync_hold_self_duration']?.state ?? '30'; return 'Hold battery at current SoC for ' + dur + ' min?'; ]]]",
              },
            },
          },
          {
            type: 'custom:button-card',
            entity: batteryModeEntity,
            triggers_update: [batteryModeEntity],
            name: `[[[ return states['${batteryModeEntity}']?.attributes?.command_status === 'restore_pending' ? 'Restoring…' : 'Restore'; ]]]`,
            icon: 'mdi:battery-sync',
            styles: {
              card: [
                { height: '40px' },
                { 'border-radius': '18px' },
                { padding: '4px 12px' },
                { background: 'rgba(var(--rgb-green-color, 76, 175, 80), 0.1)' },
              ],
              grid: [
                { 'grid-template-areas': '"i n"' },
                { 'grid-template-columns': '24px 1fr' },
              ],
              icon: [
                { 'grid-area': 'i' },
                { width: '24px' },
                { color: 'var(--green-color, #4CAF50)' },
              ],
              name: [
                { 'grid-area': 'n' },
                { 'text-align': 'left' },
                { 'padding-left': '8px' },
                { 'font-weight': '600' },
              ],
            },
            tap_action: {
              action: 'call-service',
              service: 'power_sync.restore_normal',
              confirmation: { text: 'Restore normal battery operation?' },
            },
          },
        ],
      },
    ],
  };
}

function _teslaEnergySiteControls(findEntity, findVppSwitches) {
  // Resolve all the entity_ids the strategy supports for Tesla Energy Sites.
  const backupReserve = findEntity('number', 'backup_reserve');
  const offGridReserve = findEntity('number', 'off_grid_ev_reserve');
  const operationMode = findEntity('select', 'operation_mode');
  const exportRule = findEntity('select', 'grid_export_rule');
  const gridCharging = findEntity('switch', 'grid_charging');
  const stormWatch = findEntity('switch', 'storm_watch');
  const stormActive = findEntity('binary_sensor', 'storm_watch_active');
  const manualOverride = findEntity('binary_sensor', 'manual_export_override');
  const vppSwitches = findVppSwitches();

  // Diagnostic log so missing entities are visible in the browser console.
  // Shown once per dashboard render; helps debug the "only grid charging
  // shows" class of report when a user's entity_id naming doesn't match.
  try {
    const report = {
      backupReserve, offGridReserve, operationMode, exportRule,
      gridCharging, stormWatch, stormActive, manualOverride,
      vppCount: vppSwitches.length,
    };
    console.debug('[PowerSync Strategy] Tesla Energy Site controls:', report);
  } catch (_) { /* ignore */ }

  const cards = [];

  // ── Slider row: backup reserve + off-grid EV reserve (when supported) ──
  const sliders = [];
  if (backupReserve) {
    sliders.push({
      type: 'tile',
      entity: backupReserve,
      name: 'Backup Reserve',
      icon: 'mdi:battery-lock',
      vertical: false,
    });
  }
  if (offGridReserve) {
    sliders.push({
      type: 'tile',
      entity: offGridReserve,
      name: 'Off-Grid EV Reserve',
      icon: 'mdi:car-electric',
      vertical: false,
    });
  }
  if (sliders.length > 0) {
    cards.push({
      type: 'grid',
      columns: sliders.length === 2 ? 2 : 1,
      square: false,
      cards: sliders,
    });
  }

  // ── Select row: operation mode + grid export rule (side-by-side) ──
  const selects = [];
  const controlMethod = findEntity('select', 'tesla_control_method');
  if (controlMethod) {
    selects.push({ type: 'tile', entity: controlMethod, name: 'Preferred battery control', icon: 'mdi:battery-sync', vertical: false });
  }
  if (operationMode) {
    selects.push({
      type: 'tile',
      entity: operationMode,
      name: 'Operation Mode',
      icon: 'mdi:cog-transfer',
      vertical: false,
    });
  }
  if (exportRule) {
    selects.push({
      type: 'tile',
      entity: exportRule,
      name: 'Grid Export',
      icon: 'mdi:transmission-tower-export',
      vertical: false,
    });
  }
  if (selects.length > 0) {
    cards.push({
      type: 'grid',
      columns: selects.length === 2 ? 2 : 1,
      square: false,
      cards: selects,
    });
  }

  // ── Toggle row: grid charging + storm watch + each VPP program ──
  const toggles = [];
  if (gridCharging) {
    toggles.push({
      type: 'tile',
      entity: gridCharging,
      name: 'Powerwall Grid Charging',
      icon: 'mdi:transmission-tower-import',
      vertical: false,
    });
  }
  if (stormWatch) {
    toggles.push({
      type: 'tile',
      entity: stormWatch,
      name: 'Storm Watch',
      icon: 'mdi:weather-lightning',
      vertical: false,
    });
  }
  for (const sw of vppSwitches) {
    const tail = sw.split('_vpp_').pop() || '';
    const label = tail
      .split('_').filter(Boolean)
      .map((w) => w.charAt(0).toUpperCase() + w.slice(1))
      .join(' ');
    toggles.push({
      type: 'tile',
      entity: sw,
      name: label ? `VPP: ${label}` : 'VPP Program',
      icon: 'mdi:transmission-tower',
      vertical: false,
    });
  }
  if (toggles.length > 0) {
    // Split into rows of 2 for better mobile layout
    cards.push({
      type: 'grid',
      columns: Math.min(2, toggles.length),
      square: false,
      cards: toggles,
    });
  }

  // ── Status row: storm active + manual export override + grid services + calibration + PTO ──
  const gridServicesActive = findEntity('binary_sensor', 'grid_services_active');
  const calibrationActive = findEntity('binary_sensor', 'calibration_active');
  const permissionToOperate = findEntity('binary_sensor', 'permission_to_operate');
  const statuses = [];
  if (stormActive) {
    statuses.push({ entity: stormActive, name: 'Storm Watch Active', icon: 'mdi:weather-lightning-rainy' });
  }
  if (gridServicesActive) {
    statuses.push({ entity: gridServicesActive, name: 'Grid Services Active', icon: 'mdi:transmission-tower-export' });
  }
  if (calibrationActive) {
    statuses.push({ entity: calibrationActive, name: 'Calibration Active', icon: 'mdi:battery-sync' });
  }
  if (permissionToOperate) {
    statuses.push({ entity: permissionToOperate, name: 'Permission to Operate', icon: 'mdi:check-decagram' });
  }
  if (manualOverride) {
    statuses.push({ entity: manualOverride, name: 'Manual Export Override', icon: 'mdi:hand-back-right' });
  }
  if (statuses.length > 0) {
    cards.push({
      type: 'entities',
      title: null,
      show_header_toggle: false,
      state_color: true,
      entities: statuses,
    });
  }

  if (cards.length === 0) return null;

  return {
    type: 'vertical-stack',
    cards: [
      {
        type: 'markdown',
        content: '## ⚡ Tesla Energy Site\n_Powerwall and site-level controls_',
        card_mod: { style: 'ha-card { padding: 8px 16px 0; background: none; border: none; box-shadow: none; }' },
      },
      ...cards,
    ],
  };
}

function _powerwallStatus(e, hasE) {
  // Live Powerwall vitals: backup runtime, capacity, lifetime totals.
  // Each row is added only when the underlying sensor has a value, so the
  // section gracefully scales from a fresh install (no lifetime data yet) to
  // a long-running site (full energy history).
  const live = [];
  if (hasE('backup_time_remaining')) {
    live.push({ entity: e('backup_time_remaining'), name: 'Backup Time Remaining', icon: 'mdi:timer-sand' });
  }
  if (hasE('energy_left')) {
    live.push({ entity: e('energy_left'), name: 'Energy Available', icon: 'mdi:battery-50' });
  }
  if (hasE('total_pack_energy')) {
    live.push({ entity: e('total_pack_energy'), name: 'Pack Capacity', icon: 'mdi:battery-high' });
  }
  if (hasE('grid_services_power')) {
    live.push({ entity: e('grid_services_power'), name: 'Grid Services Power', icon: 'mdi:transmission-tower' });
  }

  const lifetime = [];
  if (hasE('lifetime_solar_energy')) {
    lifetime.push({ entity: e('lifetime_solar_energy'), name: 'Solar', icon: 'mdi:solar-power-variant' });
  }
  if (hasE('lifetime_grid_import')) {
    lifetime.push({ entity: e('lifetime_grid_import'), name: 'Grid Import', icon: 'mdi:transmission-tower-import' });
  }
  if (hasE('lifetime_grid_export')) {
    lifetime.push({ entity: e('lifetime_grid_export'), name: 'Grid Export', icon: 'mdi:transmission-tower-export' });
  }
  if (hasE('lifetime_battery_charged')) {
    lifetime.push({ entity: e('lifetime_battery_charged'), name: 'Battery Charged', icon: 'mdi:battery-charging-100' });
  }
  if (hasE('lifetime_battery_discharged')) {
    lifetime.push({ entity: e('lifetime_battery_discharged'), name: 'Battery Discharged', icon: 'mdi:battery-arrow-down' });
  }
  if (hasE('lifetime_home_consumption')) {
    lifetime.push({ entity: e('lifetime_home_consumption'), name: 'Home Consumption', icon: 'mdi:home-lightning-bolt' });
  }

  if (live.length === 0 && lifetime.length === 0) return null;

  const cards = [];
  if (live.length > 0) {
    cards.push({
      type: 'entities',
      title: 'Powerwall Status',
      show_header_toggle: false,
      entities: live,
    });
  }
  if (lifetime.length > 0) {
    cards.push({
      type: 'entities',
      title: 'Lifetime Energy',
      show_header_toggle: false,
      entities: lifetime,
    });
  }
  return { type: 'vertical-stack', cards };
}

function _optimizerStatus(e, showForceChargeWindows = false, showForceDischargeWindows = false, monitoringEntity = null) {
  const statusEntity = e('optimization_status');
  // In Monitoring mode the action is only the plan, so say so up front.
  const monitoringCheck = monitoringEntity ? `states[${JSON.stringify(monitoringEntity)}]?.state === 'on'` : 'false';
  const nextEntity = e('optimization_next_action');
  const forceChargeWindowsEntity = e('optimization_force_charge_windows');
  const forceDischargeWindowsEntity = e('optimization_force_discharge_windows');
  const cards = [{
    type: 'custom:button-card',
    entity: statusEntity,
    name: 'Optimiser',
    show_icon: true,
    show_name: true,
    show_label: true,
    label: `[[[
      const current = states['${statusEntity}'];
      const next = states['${nextEntity}'];
      if (!current || current.state === 'unavailable' || current.state === 'unknown')
        return 'Not available';
      const action = (current.state || 'idle').replace('_', ' ');
      const powerW = Number(current.attributes?.power_w ?? 0);
      const powerStr = Math.abs(powerW) >= 1000
        ? (powerW / 1000).toFixed(1) + ' kW'
        : Math.round(powerW) + ' W';
      let line1 = action.charAt(0).toUpperCase() + action.slice(1);
      if (powerW) line1 += ' @ ' + powerStr;
      if (${monitoringCheck}) line1 = 'Monitoring only, no commands sent. Plan: ' + line1;
      if (current.attributes?.idle_hold_active) {
        const holdPct = Number(current.attributes?.idle_hold_reserve_percent);
        const holdText = Number.isFinite(holdPct)
          ? 'holding SOC at ' + Math.round(holdPct) + '%'
          : 'temporary hold';
        line1 += ' - ' + holdText;
      }
      if (current.attributes?.charge_by_time_enabled) {
        const targetSocValue = current.attributes?.charge_by_time_target_soc;
        const targetSoc = targetSocValue === null || targetSocValue === undefined || targetSocValue === ''
          ? NaN
          : Number(targetSocValue);
        const targetTime = String(current.attributes?.charge_by_time_target_time || '').trim();
        const targetParts = [];
        if (Number.isFinite(targetSoc)) targetParts.push(Math.round(targetSoc) + '%');
        if (targetTime) targetParts.push('by ' + targetTime);
        line1 += ' | Charge By Time' + (targetParts.length ? ': ' + targetParts.join(' ') : '');
      }
      if (next && next.state && next.state !== 'unknown' && next.state !== 'unavailable') {
        const nextAction = (next.state || '').replace('_', ' ');
        const nextTime = next.attributes?.time;
        if (nextAction && nextTime) {
          const d = new Date(nextTime);
          const timeStr = d.toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'});
          return line1 + '  \\u2192  ' + nextAction + ' at ' + timeStr;
        }
      }
      return line1;
    ]]]`,
    icon: `[[[
      const s = states['${statusEntity}']?.state;
      if (s === 'charge') return 'mdi:battery-charging';
      if (s === 'discharge' || s === 'export') return 'mdi:battery-arrow-down';
      if (s === 'self_consumption') return 'mdi:home-battery';
      return 'mdi:battery-sync';
    ]]]`,
    styles: {
      card: [
        { 'border-radius': '16px' },
        { padding: '12px' },
        {
          background: `[[[
            const s = states['${statusEntity}']?.state;
            if (s === 'charge') return 'linear-gradient(135deg, rgba(33, 150, 243, 0.15) 0%, rgba(33, 150, 243, 0.05) 100%)';
            if (s === 'discharge' || s === 'export') return 'linear-gradient(135deg, rgba(255, 152, 0, 0.15) 0%, rgba(255, 152, 0, 0.05) 100%)';
            if (s === 'self_consumption') return 'linear-gradient(135deg, rgba(76, 175, 80, 0.15) 0%, rgba(76, 175, 80, 0.05) 100%)';
            return 'linear-gradient(135deg, rgba(158, 158, 158, 0.10) 0%, rgba(158, 158, 158, 0.05) 100%)';
          ]]]`,
        },
      ],
      grid: [
        { 'grid-template-areas': '"i n" "i l"' },
        { 'grid-template-columns': 'min-content 1fr' },
        { 'column-gap': '10px' },
        { 'row-gap': '2px' },
        { 'align-items': 'center' },
      ],
      icon: [
        { width: '28px' },
        {
          color: `[[[
            const s = states['${statusEntity}']?.state;
            if (s === 'charge') return 'var(--blue-color, #2196F3)';
            if (s === 'discharge' || s === 'export') return 'var(--orange-color, #FF9800)';
            if (s === 'self_consumption') return 'var(--green-color, #4CAF50)';
            return 'var(--disabled-text-color)';
          ]]]`,
        },
      ],
      name: [
        { 'justify-self': 'start' },
        { 'font-weight': '700' },
        { 'font-size': '16px' },
      ],
      label: [
        { 'justify-self': 'start' },
        { opacity: '0.85' },
        { 'font-size': '14px' },
      ],
    },
    tap_action: { action: 'more-info' },
  }];

  if (showForceChargeWindows || showForceDischargeWindows) {
    cards.push({
      type: 'custom:button-card',
      name: 'Planned Battery Windows',
      icon: 'mdi:calendar-clock',
      show_icon: true,
      show_name: true,
      show_label: true,
      triggers_update: [
        ...(showForceChargeWindows ? [forceChargeWindowsEntity] : []),
        ...(showForceDischargeWindows ? [forceDischargeWindowsEntity] : []),
      ],
      label: `[[[
        const sensors = [
          ${showForceChargeWindows ? `'${forceChargeWindowsEntity}'` : 'null'},
          ${showForceDischargeWindows ? `'${forceDischargeWindowsEntity}'` : 'null'},
        ].filter(Boolean);
        const count = sensors.reduce((sum, entityId) => {
          const n = Number(states[entityId]?.attributes?.count ?? 0);
          return sum + (Number.isFinite(n) ? n : 0);
        }, 0);
        if (!count) return 'No forced charge or discharge windows in the next 24h';
        return count + ' upcoming window' + (count === 1 ? '' : 's');
      ]]]`,
      custom_fields: {
        windows: `[[[
          const inputs = [
            ${showForceChargeWindows ? `{entityId: '${forceChargeWindowsEntity}', kind: 'charge'}` : 'null'},
            ${showForceDischargeWindows ? `{entityId: '${forceDischargeWindowsEntity}', kind: 'discharge'}` : 'null'},
          ].filter(Boolean);
          const fmtTime = (value) => {
            if (!value) return '--:--';
            const d = new Date(value);
            if (Number.isNaN(d.getTime())) return '--:--';
            return d.toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'});
          };
          const fmtDuration = (minutes) => {
            const mins = Number(minutes || 0);
            if (!Number.isFinite(mins) || mins <= 0) return '';
            if (mins < 60) return Math.round(mins) + ' min';
            const hours = Math.floor(mins / 60);
            const rem = Math.round(mins % 60);
            return hours + 'h' + (rem ? ' ' + rem + 'm' : '');
          };
          const fmtPower = (watts) => {
            const value = Number(watts || 0);
            if (!Number.isFinite(value) || Math.abs(value) < 1) return '';
            return Math.abs(value) >= 1000
              ? (Math.abs(value) / 1000).toFixed(1) + ' kW'
              : Math.round(Math.abs(value)) + ' W';
          };
          const labelFor = (entry) => {
            if (entry.kind === 'charge') return 'Charge';
            return entry.action === 'export' ? 'Export' : 'Discharge';
          };
          const entries = inputs.flatMap(({entityId, kind}) => {
            const windows = states[entityId]?.attributes?.windows;
            if (!Array.isArray(windows)) return [];
            return windows.map((window) => ({...window, entityId, kind}));
          }).filter((entry) => entry.start_time && entry.end_time)
            .sort((a, b) => new Date(a.start_time) - new Date(b.start_time));

          const style = '<style>' +
            '.ps-window-list{display:grid;gap:8px;margin-top:10px;}' +
            '.ps-window-row{display:grid;grid-template-columns:auto 1fr auto;gap:10px;align-items:center;padding:9px 10px;border-radius:10px;background:var(--ha-card-background,var(--card-background-color,#fff));border:1px solid var(--divider-color);}' +
            '.ps-window-row.charge{border-left:4px solid var(--blue-color,#2196f3);}' +
            '.ps-window-row.discharge{border-left:4px solid var(--orange-color,#ff9800);}' +
            '.ps-pill{font-size:11px;font-weight:800;letter-spacing:0;text-transform:uppercase;line-height:1;padding:6px 7px;border-radius:999px;}' +
            '.ps-window-row.charge .ps-pill{color:var(--blue-color,#2196f3);background:rgba(33,150,243,.12);}' +
            '.ps-window-row.discharge .ps-pill{color:var(--orange-color,#ff9800);background:rgba(255,152,0,.14);}' +
            '.ps-times{font-size:14px;font-weight:700;color:var(--primary-text-color);line-height:1.25;}' +
            '.ps-meta{font-size:12px;color:var(--secondary-text-color);line-height:1.25;margin-top:2px;}' +
            '.ps-power{font-size:13px;font-weight:800;color:var(--primary-text-color);white-space:nowrap;}' +
            '.ps-empty{margin-top:10px;padding:10px;border-radius:10px;background:rgba(127,127,127,.08);color:var(--secondary-text-color);font-size:13px;text-align:left;}' +
            '</style>';

          if (!entries.length) {
            return style + '<div class="ps-empty">Optimizer has no forced charge, discharge, or export windows scheduled.</div>';
          }

          return style + '<div class="ps-window-list">' + entries.slice(0, 6).map((entry) => {
            const cssKind = entry.kind === 'charge' ? 'charge' : 'discharge';
            const duration = fmtDuration(entry.duration_minutes);
            const power = fmtPower(entry.power_w);
            const soc = Number.isFinite(Number(entry.soc)) ? Math.round(Number(entry.soc) * 100) + '% SoC' : '';
            const meta = [duration, soc].filter(Boolean).join(' - ');
            return '<div class="ps-window-row ' + cssKind + '">' +
              '<div class="ps-pill">' + labelFor(entry) + '</div>' +
              '<div><div class="ps-times">' + fmtTime(entry.start_time) + ' - ' + fmtTime(entry.end_time) + '</div>' +
              '<div class="ps-meta">' + (meta || 'Scheduled window') + '</div></div>' +
              '<div class="ps-power">' + power + '</div>' +
              '</div>';
          }).join('') + (entries.length > 6
            ? '<div class="ps-empty">+' + (entries.length - 6) + ' more window' + (entries.length - 6 === 1 ? '' : 's') + '</div>'
            : '') + '</div>';
        ]]]`,
      },
      styles: {
        card: [
          { 'border-radius': '16px' },
          { padding: '12px' },
          { background: 'linear-gradient(135deg, rgba(33, 150, 243, 0.08) 0%, rgba(255, 152, 0, 0.08) 100%)' },
        ],
        grid: [
          { 'grid-template-areas': '"i n" "i l" "windows windows"' },
          { 'grid-template-columns': 'min-content 1fr' },
          { 'column-gap': '10px' },
          { 'row-gap': '2px' },
          { 'align-items': 'center' },
        ],
        img_cell: [
          { width: '32px' },
          { height: '32px' },
          { 'align-self': 'start' },
        ],
        icon: [
          { width: '28px' },
          { color: 'var(--primary-color)' },
        ],
        name: [
          { 'justify-self': 'start' },
          { 'font-weight': '700' },
          { 'font-size': '16px' },
        ],
        label: [
          { 'justify-self': 'start' },
          { opacity: '0.85' },
          { 'font-size': '13px' },
          { 'text-align': 'left' },
        ],
        custom_fields: {
          windows: [
            { 'grid-area': 'windows' },
            { width: '100%' },
          ],
        },
      },
      tap_action: { action: 'none' },
    });
  }

  return {
    type: 'vertical-stack',
    cards,
  };
}

function _loadIncludesGenericEv(evPowerAttrs = {}) {
  return (
    evPowerAttrs.vehicle_id === 'generic_ev' ||
    evPowerAttrs.charger_type === 'generic'
  );
}

function _loadIncludesEv(homeLoadAttrs = {}, evPowerAttrs = {}) {
  const basis = String(homeLoadAttrs.home_load_basis || '').trim().toLowerCase();
  if (basis === 'includes_ev') return true;
  if (basis === 'excludes_ev') return false;
  return _loadIncludesGenericEv(evPowerAttrs);
}

function _teslaStyleFlow(e, hass, findSensor) {
  // Auto-detect weather entity — try common patterns
  let weatherEntity = null;
  for (const candidate of [
    'weather.home', 'weather.forecast_home',
    'weather.openweathermap', 'weather.bom',
  ]) {
    if (hass.states[candidate]) {
      weatherEntity = candidate;
      break;
    }
  }
  // Fallback: find any weather.* entity
  if (!weatherEntity) {
    const weatherKey = Object.keys(hass.states).find(k => k.startsWith('weather.'));
    if (weatherKey) weatherEntity = weatherKey;
  }

  const config = {
    type: 'custom:power-sync-energy-flow',
    show_header: false,
    dynamic_background: true,
    language: 'en',
    grid_invert: false,
    battery_invert: true,
    canonical_ev_loadpoints: true,
    ev_hide_when_idle: false,
    ev_min_w: 50,
    thresholds: { solar_min_w: 50, grid_min_w: 50, battery_min_w: 50 },
    entities: {
      solar_power: e('solar_power'),
      grid_power: e('grid_power'),
      grid_status: e('grid_status'),
      battery_power: e('battery_power'),
      load_power: e('home_load'),
      battery_level: e('battery_level'),
      sun: 'sun.sun',
    },
  };

  // Add weather if found
  if (weatherEntity) {
    config.entities.weather = weatherEntity;
  }

  // Add EV if sensors exist
  const evPower = e('ev_power');
  if (hass.states[evPower]) {
    config.entities.ev_power = evPower;
    const matchedVehicleName = String(hass.states[evPower]?.attributes?.vehicle_name || '').trim();
    if (matchedVehicleName && !/^wall connector$/i.test(matchedVehicleName)) {
      config.ev_label = matchedVehicleName;
    }
    const evBattery = e('ev_battery_level');
    if (hass.states[evBattery]) {
      config.entities.ev_battery = evBattery;
    }
    const evPowerAttrs = hass.states[evPower]?.attributes || {};
    const homeLoadAttrs = hass.states[config.entities.load_power]?.attributes || {};
    if (_loadIncludesEv(homeLoadAttrs, evPowerAttrs)) {
      // Legacy inverter/site load normally includes a generic charger's draw.
      // Canonically normalized Home Load declares its basis and must not be
      // adjusted a second time by the flow card.
      config.load_includes_ev = true;
    }
    if (
      !config.entities.ev_presence &&
      (Object.prototype.hasOwnProperty.call(evPowerAttrs, 'is_connected') ||
        Object.prototype.hasOwnProperty.call(evPowerAttrs, 'is_charging'))
    ) {
      config.entities.ev_presence = evPower;
    }
    // Auto-detect EV presence sensor (shows car even when idle/not charging)
    // Searches: Tesla BLE charge flap, Teslemetry BT charging state,
    // Tesla Fleet charge cable/charging state, Wallbox/Easee/OCPP status
    if (!config.entities.ev_presence) {
      const evPresenceCandidates = Object.keys(hass.states).filter(eid => {
        // Tesla BLE charge flap (binary_sensor.*_charge_flap)
        if (eid.startsWith('binary_sensor.') && eid.endsWith('_charge_flap')) return true;
        // Tesla Fleet / Teslemetry charge cable (binary_sensor.*_charge_cable)
        if (eid.startsWith('binary_sensor.') && eid.endsWith('_charge_cable')) return true;
        // Wallbox connected sensor
        if (eid.startsWith('binary_sensor.') && eid.includes('wallbox') && eid.includes('plugged')) return true;
        // Easee cable locked (indicates plugged in)
        if (eid.startsWith('binary_sensor.') && eid.includes('easee') && eid.includes('cable_locked')) return true;
        return false;
      });
      if (evPresenceCandidates.length > 0) {
        config.entities.ev_presence = evPresenceCandidates[0];
      } else {
        // Fallback: use any *_charging_state sensor as pseudo-presence
        // States like "Charging", "Complete", "Connected", "Stopped" = present
        // "Disconnected", "unknown", "unavailable" = absent
        const chargingStateSensor = Object.keys(hass.states).find(eid =>
          eid.startsWith('sensor.') && eid.endsWith('_charging_state') &&
          !eid.includes('power_sync')
        );
        if (chargingStateSensor) {
          config.entities.ev_presence = chargingStateSensor;
        }
      }
    }
    // Derive EV name from Tesla/Teslemetry vehicle entity prefix
    // e.g. binary_sensor.primary_ev_charge_cable → "Primary EV"
    // e.g. sensor.primary_ev_charging → "Primary EV"
    if (!config.ev_label) {
      // Prefer _charge_cable (Teslemetry/Fleet — uses vehicle name like "primary_ev")
      // over _charge_flap (BLE — uses device name like "teslable")
      const evNameEntity =
        Object.keys(hass.states).find(eid =>
          eid.startsWith('binary_sensor.') && eid.endsWith('_charge_cable')
        ) ||
        config.entities.ev_presence ||
        Object.keys(hass.states).find(eid =>
          eid.startsWith('sensor.') && eid.endsWith('_charging') &&
          !eid.includes('power_sync')
        );
      if (evNameEntity) {
        // Try friendly_name from the device first (e.g. "Primary EV")
        const friendlyName = hass.states[evNameEntity]?.attributes?.friendly_name || '';
        // Extract prefix from entity_id: binary_sensor.primary_ev_charge_cable → primary_ev
        const entitySuffix = evNameEntity.split('.')[1] || '';
        const suffixes = ['_charge_flap', '_charge_cable', '_charging_state', '_charging',
          '_charger', '_plugged_in', '_cable_locked'];
        let prefix = '';
        for (const s of suffixes) {
          if (entitySuffix.endsWith(s)) {
            prefix = entitySuffix.slice(0, -s.length);
            break;
          }
        }
        if (prefix) {
          // Capitalize: primary_ev → Primary EV, my_car → My Car
          config.ev_label = prefix.split('_').map(w => w.charAt(0).toUpperCase() + w.slice(1)).join(' ');
        } else if (friendlyName && !friendlyName.toLowerCase().includes('ev power')) {
          // Use friendly_name if it's not the generic PowerSync sensor name
          config.ev_label = friendlyName.replace(/\s*(charge|charging|cable|flap|state).*$/i, '').trim();
        }
      }
    }
  }

  // Keep string-level PV telemetry in the details table; avoid adding it to the
  // house scene by default, where it quickly becomes visual clutter.

  // Sigenergy DC/AC PV split
  const pvDc = e('pv_dc_power');
  const pvAc = e('pv_ac_power');
  if (hass.states[pvDc]) {
    config.entities.roof_a_power = pvDc;
    config.roof_a_label = 'DC Solar';
  }
  if (hass.states[pvAc]) {
    config.entities.roof_b_power = pvAc;
    config.roof_b_label = 'AC Solar';
  }

  return config;
}

function _powerFlow(e) {
  return {
    type: 'custom:power-flow-card-plus',
    entities: {
      battery: {
        entity: e('battery_power'),
        state_of_charge: e('battery_level'),
        name: 'Battery',
        color_icon: true,
        display_state: 'two_way',
      },
      grid: {
        entity: e('grid_power'),
        name: 'Grid',
        color_icon: true,
        display_state: 'two_way',
      },
      solar: {
        entity: e('solar_power'),
        name: 'Solar',
        color_icon: true,
        display_state: 'one_way',
      },
      home: {
        entity: e('home_load'),
        name: 'Home',
        color_icon: true,
      },
    },
    watt_threshold: 0,
    kw_decimals: 2,
    min_flow_rate: 0.75,
    max_flow_rate: 6,
    display_zero_lines: false,
    clickable_entities: true,
    use_new_flow_rate_model: true,
  };
}

function _priceChart(e, hass) {
  const importMeta = _priceMeta(hass, e('current_import_price'));
  return {
    type: 'custom:power-sync-chart',
    title: 'Actual Prices - Today',
    description: 'Recorded import and export prices from midnight to now. Future hours are left blank.',
    mode: 'history',
    recordedHistory: true,
    historyHours: 24,
    historyRange: 'today',
    height: 255,
    yUnit: importMeta.minorPriceUnit,
    yUnitCompact: true,
    yMultiplier: 100,
    pricePrecision: true,
    zeroBaseline: true,
    stepLine: true,
    series: [
      {
        entity: e('current_import_price'),
        name: 'Import Price',
        color: '#FF9800',
      },
      {
        entity: e('current_export_price'),
        name: 'Export Price',
        color: '#4CAF50',
      },
    ],
  };
}

function _touSchedule(e, hass) {
  const meta = _priceMeta(hass, e('tariff_schedule'));
  return {
    type: 'custom:power-sync-chart',
    title: 'TOU Schedule',
    description: 'Tariff model, not price history. Hours before now may use tomorrow’s model or repeated prices.',
    entity: e('tariff_schedule'),
    mode: 'tou',
    height: 235,
    stepLine: true,
    yUnit: meta.minorPriceUnit,
    yUnitCompact: true,
    yMultiplier: 100,
    pricePrecision: true,
    hideZeroTickLabel: true,
    series: [
      { key: 'buy', name: 'Buy Price', color: '#FF9800' },
      { key: 'sell', name: 'Sell Price', color: '#4CAF50' },
    ],
  };
}

function _lpForecastSummary(e, has) {
  const items = [
    { entity: e('lp_solar_forecast'), name: 'Solar Forecast', icon: 'mdi:solar-power-variant' },
    { entity: e('lp_load_forecast'), name: 'Load Forecast', icon: 'mdi:home-lightning-bolt' },
  ];
  if (has(e('lp_import_price_forecast'))) {
    items.push({ entity: e('lp_import_price_forecast'), name: 'Import Price Avg', icon: 'mdi:cash-clock', price: true });
  }
  if (has(e('lp_export_price_forecast'))) {
    items.push({ entity: e('lp_export_price_forecast'), name: 'Export Price Avg', icon: 'mdi:cash-clock', price: true });
  }
  return { type: 'custom:power-sync-forecast-summary', items };
}

function _lpSolarLoadChart(e) {
  return {
    type: 'custom:power-sync-chart',
    title: 'LP Forecast - Solar & Load (48h)',
    mode: 'forecast',
    intervalMinutes: 5,
    height: 260,
    yUnit: 'kW',
    yMin: 0,
    bands: [
      {
        key: 'system_curtailment',
        entity: e('lp_solar_forecast'),
        lowerAttribute: 'planned_forecast_values_kw',
        lowerFallbackAttribute: 'forecast_values_kw',
        deltaAttribute: 'curtailment_values_kw',
        name: 'System Curtailment',
        color: '#607D8B',
        opacity: 0.22,
      },
    ],
    series: [
      { key: 'raw_solar', entity: e('lp_solar_forecast'), attribute: 'raw_forecast_values_kw', name: 'Raw Solar', color: '#B0A46A', strokeWidth: 1.8, strokeDasharray: '6,4' },
      { key: 'planned_solar', entity: e('lp_solar_forecast'), attribute: 'planned_forecast_values_kw', fallbackAttribute: 'forecast_values_kw', name: 'Planned Solar', color: '#FFD700', fill: true },
      { entity: e('lp_load_forecast'), attribute: 'forecast_values_kw', name: 'Load', color: '#9C27B0' },
    ],
  };
}

function _lpPriceChart(e, hass) {
  const meta = _priceMeta(hass, e('lp_import_price_forecast'));
  return {
    type: 'custom:power-sync-chart',
    title: 'LP Forecast - Import & Export Prices (48h)',
    mode: 'forecast',
    intervalMinutes: 5,
    height: 255,
    stepLine: true,
    yUnit: meta.minorPriceUnit,
    yUnitCompact: true,
    yMultiplier: 100,
    pricePrecision: true,
    series: [
      { entity: e('lp_import_price_forecast'), attribute: 'price_values', name: 'Import', color: '#FF9800' },
      { entity: e('lp_export_price_forecast'), attribute: 'price_values', name: 'Export', color: '#4CAF50' },
    ],
  };
}

function _lpBatteryPowerChart(e) {
  return {
    type: 'custom:power-sync-chart',
    title: 'LP Forecast - Battery Power (48h)',
    mode: 'forecast',
    intervalMinutes: 5,
    height: 255,
    stepLine: true,
    yUnit: 'kW',
    series: [
      { entity: e('lp_battery_power_forecast'), attribute: 'charge_values_kw', name: 'Charge', color: '#2196F3', fill: true },
      { entity: e('lp_battery_power_forecast'), attribute: 'home_consumption_values_kw', name: 'Powering Home', color: '#FF9800', fill: true },
      { entity: e('lp_battery_power_forecast'), attribute: 'export_values_kw', name: 'Export', color: '#4CAF50', fill: true },
    ],
  };
}

function _curtailmentStatus(e, hasDC, hasAC) {
  const cards = [];
  const dcEntity = e('solar_curtailment');
  const acEntity = e('inverter_status');

  if (hasDC) {
    cards.push({
      type: 'custom:button-card',
      entity: dcEntity,
      name: 'DC Solar',
      show_icon: true,
      show_name: true,
      show_label: true,
      label: `[[[
        const state = states['${dcEntity}']?.state;
        if (state === 'Active') {
          const confirmed = states['${dcEntity}']?.attributes?.effect_confirmed === true;
          return confirmed
            ? 'CURTAILED - Export confirmed below threshold'
            : 'CURTAILMENT - Command acknowledged; export unverified';
        }
        if (state === 'Pending') return 'PENDING - Export not confirmed';
        return 'Normal - Export allowed';
      ]]]`,
      icon: `[[[
        const state = states['${dcEntity}']?.state;
        return state === 'Active' || state === 'Pending'
          ? 'mdi:solar-power-variant-outline'
          : 'mdi:solar-power-variant';
      ]]]`,
      styles: {
        card: [
          { 'border-radius': '16px' },
          { padding: '12px' },
          {
            background: `[[[
              const state = states['${dcEntity}']?.state;
              if (state === 'Active') {
                return 'linear-gradient(135deg, rgba(244, 67, 54, 0.15) 0%, rgba(244, 67, 54, 0.05) 100%)';
              }
              return state === 'Pending'
                ? 'linear-gradient(135deg, rgba(255, 152, 0, 0.15) 0%, rgba(255, 152, 0, 0.05) 100%)'
                : 'linear-gradient(135deg, rgba(76, 175, 80, 0.15) 0%, rgba(76, 175, 80, 0.05) 100%)';
            ]]]`,
          },
        ],
        grid: [
          { 'grid-template-areas': '"i n" "i l"' },
          { 'grid-template-columns': 'min-content 1fr' },
          { 'column-gap': '10px' },
          { 'row-gap': '2px' },
          { 'align-items': 'center' },
        ],
        icon: [
          { width: '28px' },
          {
            color: `[[[
              const state = states['${dcEntity}']?.state;
              if (state === 'Active') return 'var(--red-color)';
              return state === 'Pending' ? 'var(--orange-color)' : 'var(--green-color)';
            ]]]`,
          },
        ],
        name: [
          { 'justify-self': 'start' },
          { 'font-weight': '700' },
          { 'font-size': '16px' },
        ],
        label: [
          { 'justify-self': 'start' },
          { opacity: '0.85' },
          { 'font-size': '14px' },
        ],
      },
      tap_action: { action: 'more-info' },
    });
  }

  if (hasAC) {
    cards.push({
      type: 'custom:button-card',
      entity: acEntity,
      name: 'AC Inverter',
      show_icon: true,
      show_name: true,
      show_label: true,
      label: `[[[
        const stateObj = states['${acEntity}'];
        const raw = (stateObj?.state ?? 'unknown').toLowerCase();
        const power = stateObj?.attributes?.power_limit_percent;
        const complete = stateObj?.attributes?.ac_power_complete;
        const powerW = Number(stateObj?.attributes?.power_output_w ?? 0);
        const brand = stateObj?.attributes?.brand;
        const running = (stateObj?.attributes?.running_state ?? '').toLowerCase();
        const isNight = states['sun.sun']?.state === 'below_horizon';
        const isSleep = isNight && ((powerW < 100) || (running === 'stopped')) && !['offline','error','unavailable','unknown'].includes(raw);
        const state = isSleep ? 'sleep' : raw;
        if (state === 'unavailable' || state === 'unknown') return 'Not configured';
        const telemetryWarning = complete === false ? ' - Telemetry incomplete' : '';
        if (state === 'offline') return 'Offline - Cannot reach' + telemetryWarning;
        if (state === 'error') return 'Error - Check logs' + telemetryWarning;
        if (complete === false) return (raw === 'curtailed' ? 'CURTAILED - ' : '') + 'Telemetry incomplete';
        if (state === 'curtailed') return 'CURTAILED' + (power ? ' - ' + power + '%' : '');
        if (state === 'sleep' && complete !== true) return 'Sleep' + (powerW > 0 ? ' (PID recovery)' : '');
        const title = brand ? (brand.charAt(0).toUpperCase() + brand.slice(1)) : 'Online';
        if (powerW || complete === true) return title + ' - ' + Math.round(powerW) + 'W';
        if (power) return title + ' - ' + power + '%';
        return title;
      ]]]`,
      icon: `[[[
        const raw = (states['${acEntity}']?.state ?? 'unknown').toLowerCase();
        if (states['${acEntity}']?.attributes?.ac_power_complete === false) return 'mdi:alert-circle-outline';
        const powerW = Number(states['${acEntity}']?.attributes?.power_output_w ?? 0);
        const running = (states['${acEntity}']?.attributes?.running_state ?? '').toLowerCase();
        const isNight = states['sun.sun']?.state === 'below_horizon';
        const isSleep = isNight && ((powerW < 100) || (running === 'stopped')) && !['offline','error','unavailable','unknown'].includes(raw);
        if (isSleep) return 'mdi:moon-waning-crescent';
        if (raw === 'error') return 'mdi:alert-octagon';
        return 'mdi:solar-panel';
      ]]]`,
      styles: {
        card: [
          { 'border-radius': '16px' },
          { padding: '12px' },
          {
            background: `[[[
              const stateObj = states['${acEntity}'];
              const raw = (stateObj?.state ?? 'unknown').toLowerCase();
              const powerW = Number(stateObj?.attributes?.power_output_w ?? 0);
              const running = (stateObj?.attributes?.running_state ?? '').toLowerCase();
              const isNight = states['sun.sun']?.state === 'below_horizon';
              const isSleep = isNight && ((powerW < 100) || (running === 'stopped')) && !['offline','error','unavailable','unknown'].includes(raw);
              const state = isSleep ? 'sleep' : raw;
              if (state === 'curtailed') return 'linear-gradient(135deg, rgba(244, 67, 54, 0.15) 0%, rgba(244, 67, 54, 0.05) 100%)';
              if (state === 'sleep') return 'linear-gradient(135deg, rgba(96, 125, 139, 0.15) 0%, rgba(96, 125, 139, 0.05) 100%)';
              if (state === 'offline' || state === 'error') return 'linear-gradient(135deg, rgba(255, 152, 0, 0.15) 0%, rgba(255, 152, 0, 0.05) 100%)';
              if (state === 'unavailable' || state === 'unknown') return 'linear-gradient(135deg, rgba(158, 158, 158, 0.10) 0%, rgba(158, 158, 158, 0.05) 100%)';
              return 'linear-gradient(135deg, rgba(76, 175, 80, 0.15) 0%, rgba(76, 175, 80, 0.05) 100%)';
            ]]]`,
          },
        ],
        grid: [
          { 'grid-template-areas': '"i n" "i l"' },
          { 'grid-template-columns': 'min-content 1fr' },
          { 'column-gap': '10px' },
          { 'row-gap': '2px' },
          { 'align-items': 'center' },
        ],
        icon: [
          { width: '28px' },
          {
            color: `[[[
              const raw = (states['${acEntity}']?.state ?? 'unknown').toLowerCase();
              const powerW = Number(states['${acEntity}']?.attributes?.power_output_w ?? 0);
              const running = (states['${acEntity}']?.attributes?.running_state ?? '').toLowerCase();
              const isNight = states['sun.sun']?.state === 'below_horizon';
              const isSleep = isNight && ((powerW < 100) || (running === 'stopped')) && !['offline','error','unavailable','unknown'].includes(raw);
              const state = isSleep ? 'sleep' : raw;
              if (state === 'curtailed') return 'var(--red-color)';
              if (state === 'sleep') return 'var(--blue-grey-color)';
              if (state === 'offline' || state === 'error') return 'var(--orange-color)';
              if (state === 'unavailable' || state === 'unknown') return 'var(--disabled-text-color)';
              return 'var(--green-color)';
            ]]]`,
          },
        ],
        name: [
          { 'justify-self': 'start' },
          { 'font-weight': '700' },
          { 'font-size': '16px' },
        ],
        label: [
          { 'justify-self': 'start' },
          { opacity: '0.85' },
          { 'font-size': '14px' },
        ],
      },
      tap_action: { action: 'more-info' },
    });
  }

  return {
    type: 'horizontal-stack',
    cards,
  };
}

function _acInverterControls(e) {
  const acEntity = e('inverter_status');
  const btnStyle = (bg, iconColor) => ({
    card: [
      { height: '40px' },
      { 'border-radius': '18px' },
      { padding: '0px 12px' },
      { background: bg },
    ],
    grid: [
      { 'grid-template-areas': '"i n"' },
      { 'grid-template-columns': 'min-content auto' },
    ],
    icon: [
      { color: iconColor },
      { width: '20px' },
    ],
    name: [
      { 'font-size': '12px' },
      { 'font-weight': '600' },
      { 'white-space': 'nowrap' },
    ],
  });

  return {
    type: 'conditional',
    conditions: [
      { condition: 'state', entity: acEntity, state_not: 'unavailable' },
      { condition: 'state', entity: acEntity, state_not: 'unknown' },
    ],
    card: {
      type: 'grid',
      columns: 3,
      square: false,
      cards: [
        {
          type: 'custom:button-card',
          name: 'Load Follow',
          icon: 'mdi:home-lightning-bolt',
          styles: btnStyle('rgba(var(--rgb-orange-color, 255, 152, 0), 0.12)', 'var(--orange-color, #FF9800)'),
          tap_action: {
            action: 'call-service',
            service: 'power_sync.curtail_inverter',
            data: { mode: 'load_following' },
            confirmation: { text: 'Limit inverter to home load only?' },
          },
        },
        {
          type: 'custom:button-card',
          name: 'Shutdown',
          icon: 'mdi:power-plug-off',
          styles: btnStyle('rgba(var(--rgb-red-color, 244, 67, 54), 0.12)', 'var(--red-color, #F44336)'),
          tap_action: {
            action: 'call-service',
            service: 'power_sync.curtail_inverter',
            data: { mode: 'shutdown' },
            confirmation: { text: 'Fully shut down inverter (0% output)?' },
          },
        },
        {
          type: 'custom:button-card',
          name: 'Restore',
          icon: 'mdi:power-plug',
          styles: btnStyle('rgba(var(--rgb-green-color, 76, 175, 80), 0.12)', 'var(--green-color, #4CAF50)'),
          tap_action: {
            action: 'call-service',
            service: 'power_sync.restore_inverter',
            confirmation: { text: 'Restore inverter to normal operation?' },
          },
        },
      ],
    },
  };
}

// One entity per solar string: PVn power sensors, or Powerwall string voltage
// sensors, which carry the string's power as an attribute.
function _solarStringEntities(e, states, findSensor, findEntity, registryRows) {
  const ids = [];
  for (let idx = 1; idx <= 6; idx += 1) {
    const id = findSensor([`pv${idx}_power`, `pv_${idx}_power`, `pv_power_${idx}`, `ppv${idx}`]) || e(`pv${idx}_power`);
    if (states[id] && !ids.includes(id)) ids.push(id);
  }
  if (ids.length) return ids;
  const rows = registryRows || [];
  const paired = findEntity('binary_sensor', 'powerwall_local_paired');
  const entryId = rows.find(row => row.entity_id === paired)?.config_entry_id;
  if (!entryId) return ids;
  return rows.filter(row => row.platform === 'power_sync' && row.config_entry_id === entryId && states[row.entity_id]
    && row.unique_id?.startsWith(`${entryId}_solar_string_`) && row.unique_id.endsWith('_voltage'))
    .sort((a, b) => a.unique_id.localeCompare(b.unique_id))
    .map(row => row.entity_id);
}

function _pvStringSensors(e, hass, findSensor) {
  const pvStringEntities = [];
  const extraEntities = [];
  const resolveSensor = (names, fallback) =>
    (typeof findSensor === 'function' ? findSensor(names) : null) || e(fallback);
  const isAvailable = (entity) => {
    const state = hass?.states?.[entity]?.state;
    return state != null && !['unknown', 'unavailable', 'none'].includes(String(state).toLowerCase());
  };
  const numericState = (entity) => {
    if (!isAvailable(entity)) return null;
    const value = Number(hass.states[entity].state);
    return Number.isFinite(value) ? value : null;
  };
  const powerWatts = (entity) => {
    const value = numericState(entity);
    if (value == null) return null;
    const unit = String(hass.states[entity]?.attributes?.unit_of_measurement || '').toLowerCase();
    return unit === 'kw' ? value * 1000 : value;
  };
  const hasMeaningfulPower = (entity) => {
    const watts = powerWatts(entity);
    return watts != null && Math.abs(watts) > 25;
  };
  const hasMeaningfulCurrent = (entity) => {
    const amps = numericState(entity);
    return amps != null && Math.abs(amps) > 0.1;
  };
  const rowFor = (entity, name, icon) => {
    if (!entity || !hass?.states?.[entity]) return;
    const row = { entity, name };
    if (icon) row.icon = icon;
    return row;
  };
  const addStringRow = (entity, name, icon) => {
    if (!isAvailable(entity)) return;
    const row = rowFor(entity, name, icon);
    if (row) pvStringEntities.push(row);
  };
  const addString = (powerEntity, voltageEntity, currentEntity, label) => {
    if (!hasMeaningfulPower(powerEntity) && !hasMeaningfulCurrent(currentEntity)) return;
    addStringRow(powerEntity, `${label} Power`, 'mdi:solar-panel');
    addStringRow(voltageEntity, `${label} Voltage`, 'mdi:sine-wave');
    addStringRow(currentEntity, `${label} Current`, 'mdi:current-dc');
  };
  const addExtra = (entity, name, icon) => {
    if (!isAvailable(entity)) return;
    const row = rowFor(entity, name, icon);
    if (row) extraEntities.push(row);
  };

  for (let idx = 1; idx <= 6; idx += 1) {
    addString(
      resolveSensor([`pv${idx}_power`, `pv_${idx}_power`, `pv_power_${idx}`, `ppv${idx}`], `pv${idx}_power`),
      resolveSensor([`pv${idx}_voltage`, `pv_${idx}_voltage`, `pv_voltage_${idx}`, `vpv${idx}`], `pv${idx}_voltage`),
      resolveSensor([`pv${idx}_current`, `pv_${idx}_current`, `pv_current_${idx}`, `ipv${idx}`], `pv${idx}_current`),
      `PV${idx}`,
    );
  }

  if (pvStringEntities.length === 0) return null;

  addExtra(e('ct2_power'), 'CT2 Power', 'mdi:current-ac');
  addExtra(e('work_mode'), 'Work Mode', 'mdi:cog');
  addExtra(e('min_soc'), 'Min SOC', 'mdi:battery-low');
  addExtra(e('daily_battery_charge_foxess'), 'Daily Charge', 'mdi:battery-charging');
  addExtra(e('daily_battery_discharge_foxess'), 'Daily Discharge', 'mdi:battery-arrow-down');

  return {
    type: 'entities',
    title: 'PV String Details',
    show_header_toggle: false,
    entities: [...pvStringEntities, ...extraEntities],
  };
}

function _batteryHealth(e, hass) {
  return {
    type: 'custom:power-sync-battery-health',
    entity: e('battery_health'),
  };
}

function _combinedEnergyChart(e, hasHome, hasBatterySoc, hass) {
  const priceEntity = hass?.states?.[e('current_import_price')] ? e('current_import_price') : e('current_export_price');
  const priceMeta = _priceMeta(hass, priceEntity);
  const series = [
    { entity: e('solar_power'), name: 'Solar', color: '#FFD700', fill: true },
    { entity: e('grid_power'), name: 'Grid', color: '#F44336' },
    { entity: e('battery_power'), name: 'Battery', color: '#2196F3' },
  ];
  if (hasHome) {
    series.push({ entity: e('home_load'), name: 'Home', color: '#9C27B0', minValue: 0 });
  }
  if (hasBatterySoc) {
    series.push({
      entity: e('battery_level'),
      name: 'Battery SOC',
      color: '#009688',
      axis: 'right',
      minValue: 0,
      maxValue: 100,
      strokeWidth: 2.5,
    });
  }
  for (const [suffix, name, color] of [
    ['current_import_price', 'Buy Price', '#FF9800'],
    ['current_export_price', 'Sell Price', '#E91E63'],
  ]) {
    if (hass?.states?.[e(suffix)]) {
      series.push({ entity: e(suffix), name, color, axis: 'price', hiddenByDefault: true });
    }
  }
  return {
    type: 'custom:power-sync-chart',
    title: 'Energy - 24 Hours',
    priceYUnit: priceMeta.minorPriceUnit,
    priceTickUnit: priceMeta.minorUnit,
    priceYMultiplier: 100,
    mode: 'history',
    historyHours: 24,
    historyRange: 'today',
    height: 275,
    yUnit: 'kW',
    rightYUnit: '%',
    rightYUnitCompact: true,
    rightYMin: 0,
    rightYMax: 100,
    zeroBaseline: true,
    series,
  };
}

function _demandCharge(e) {
  return {
    type: 'entities',
    title: 'Demand Charge',
    show_header_toggle: false,
    entities: [
      { entity: e('in_demand_charge_period'), name: 'In Demand Period' },
      { entity: e('peak_demand_this_cycle'), name: 'Peak Demand (This Cycle)' },
      { entity: e('demand_charge_cost'), name: 'Demand Charge Cost' },
    ],
  };
}

function _powerwallLocalControl(e, hasE, findEntity) {
  const pairedEntity = findEntity('binary_sensor', 'powerwall_local_paired');
  const islandedEntity = findEntity('binary_sensor', 'powerwall_local_islanded');
  const criticalAlertEntity = findEntity('binary_sensor', 'pw_critical_alert');
  const solarPermission = findEntity('switch', 'on_grid_solar_curtailment');
  const calibrationEntity = findEntity('binary_sensor', 'calibration_active');
  const statusEntities = [
    {
      entity: pairedEntity,
      name: 'Paired',
      icon: 'mdi:key-variant',
    },
    {
      entity: islandedEntity,
      name: 'Off-Grid',
      icon: 'mdi:transmission-tower-off',
    },
  ];
  if (hasE && hasE('pw_system_island_state')) {
    statusEntities.push({
      entity: e('pw_system_island_state'),
      name: 'Island State',
      icon: 'mdi:transmission-tower',
    });
  }
  if (hasE && hasE('pw_count')) {
    statusEntities.push({
      entity: e('pw_count'),
      name: 'Powerwalls',
      icon: 'mdi:battery-multiple',
    });
  }
  if (hasE && hasE('pw_active_alerts')) {
    statusEntities.push({
      entity: e('pw_active_alerts'),
      name: 'Active Alerts',
      icon: 'mdi:alert-circle',
    });
  }
  if (hasE && hasE('pw_v1r_device')) {
    statusEntities.push({
      entity: e('pw_v1r_device'),
      name: 'v1r Device',
      icon: 'mdi:developer-board',
    });
  }
  if (hasE && hasE('pw_v1r_firmware')) {
    statusEntities.push({
      entity: e('pw_v1r_firmware'),
      name: 'v1r Firmware',
      icon: 'mdi:chip',
    });
  }
  if (hasE && hasE('pw_v1r_network')) {
    statusEntities.push({
      entity: e('pw_v1r_network'),
      name: 'v1r Network',
      icon: 'mdi:router-network',
    });
  }
  if (hasE && hasE('pw_v1r_internet')) {
    statusEntities.push({
      entity: e('pw_v1r_internet'),
      name: 'v1r Internet',
      icon: 'mdi:web-check',
    });
  }
  if (criticalAlertEntity) {
    statusEntities.push({
      entity: criticalAlertEntity,
      name: 'Alert Active',
      icon: 'mdi:alert-octagon',
    });
  }
  if (calibrationEntity) {
    statusEntities.push({
      entity: calibrationEntity,
      name: 'Calibration Active',
      icon: 'mdi:battery-sync',
    });
  }
  return {
    type: 'vertical-stack',
    cards: [
      {
        type: 'entities',
        title: 'Powerwall Local Control',
        show_header_toggle: false,
        state_color: true,
        entities: statusEntities,
      },
      {
        type: 'conditional',
        conditions: [
          { entity: pairedEntity, state: 'on' },
        ],
        card: {
          type: 'entities',
          show_header_toggle: false,
          entities: [
            ...(solarPermission ? [{
              entity: solarPermission,
              name: 'Allow on-grid solar curtailment',
              icon: 'mdi:solar-power-variant-outline',
            }, {
              type: 'section',
              label: 'Permission only; use with a zero/limited-export policy',
            }] : []),
            {
              entity: findEntity('switch', 'on_grid') || 'switch.power_sync_on_grid',
              name: 'On-Grid Mode',
              icon: 'mdi:transmission-tower',
            },
            {
              entity: findEntity('switch', 'off_grid') || e('off_grid'),
              name: 'Off-Grid Mode',
              icon: 'mdi:transmission-tower-off',
            },
          ],
        },
      },
    ],
  };
}

function _powerwallHealth(hass, findEntity, registryRows) {
  // Scan hass.states for per-PW sensors created by the lazy-add task.
  // The deferred-add pattern means these only exist on PW2 / supported sites,
  // so we render the section only when at least one block is discovered.
  const states = hass && hass.states ? hass.states : {};
  // Older installs keep sensor.power_sync_pwN_<metric>. Packs first added after
  // the object-id rename get a different entity_id, so also map pack sensors
  // by their registry unique_id (<entry_id>_pwN_<metric>).
  const packEntities = new Map();
  const addPackEntity = (index, suffix, entityId) => {
    if (!packEntities.has(index)) packEntities.set(index, {});
    const metrics = packEntities.get(index);
    if (!metrics[suffix]) metrics[suffix] = entityId;
  };
  const blockRe = /^sensor\.power_sync_pw(\d+)_(soc|soh|capacity|voltage|temperature)$/;
  for (const key of Object.keys(states)) {
    const m = blockRe.exec(key);
    if (m) addPackEntity(parseInt(m[1], 10), m[2], key);
  }
  const packUniqueRe = /_pw(\d+)_(soc|soh|capacity|voltage|temperature)$/;
  for (const row of registryRows || []) {
    if (row?.platform !== 'power_sync' || !row.entity_id?.startsWith('sensor.')) continue;
    if (!states[row.entity_id]) continue;
    const m = packUniqueRe.exec(row.unique_id || '');
    if (m && row.unique_id === `${row.config_entry_id}_pw${m[1]}_${m[2]}`) {
      addPackEntity(parseInt(m[1], 10), m[2], row.entity_id);
    }
  }
  const cards = [];
  const pairedEntity = findEntity('binary_sensor', 'powerwall_local_paired');
  const entryId = registryRows.find(row => row.entity_id === pairedEntity)?.config_entry_id;
  const siteEntities = entryId
    ? registryRows.filter(row => row.platform === 'power_sync'
      && row.config_entry_id === entryId && states[row.entity_id])
    : [];
  const telemetryRows = [
    ['pw_v1r_components', 'Component readings'],
    ['pw_v1r_device', 'Gateway'],
    ['pw_v1r_firmware', 'Firmware'],
    ['pw_v1r_network', 'Network'],
    ['pw_v1r_internet', 'Internet'],
    ['pw_count', 'Powerwalls'],
    ['pw_active_alerts', 'Active alerts'],
  ].map(([suffix, name]) => {
    const row = siteEntities.find(row => row.unique_id === `${entryId}_${suffix}`);
    return { entity: entryId ? row?.entity_id : findEntity('sensor', suffix), name };
  })
    .filter(row => states[row.entity]);
  if (entryId) {
    const rows = siteEntities.filter(row => row.entity_id?.startsWith('sensor.')
      && row.unique_id?.startsWith(`${entryId}_solar_string_`));
    for (const row of rows) {
      telemetryRows.push({ entity: row.entity_id });
      if (row.unique_id.endsWith('_voltage')) {
        const label = states[row.entity_id].attributes?.string_label;
        telemetryRows.push({
          type: 'attribute', entity: row.entity_id, attribute: 'power_w',
          name: label ? `Solar String ${label} Power` : 'Solar String Power', suffix: ' W',
        });
      }
    }
  }
  if (telemetryRows.length) {
    cards.push({ type: 'entities', title: 'Powerwall Telemetry', show_header_toggle: false, entities: telemetryRows });
  }
  const sortedIndices = Array.from(packEntities.keys()).sort((a, b) => a - b);
  for (const i of sortedIndices) {
    const packMetrics = packEntities.get(i);
    const entities = [];
    let title = `Powerwall ${i}`;
    for (const [suffix, label, icon] of [
      ['soc', 'SOC', 'mdi:battery'],
      ['soh', 'State of Health', 'mdi:battery-heart'],
      ['capacity', 'Capacity', 'mdi:battery-high'],
      ['voltage', 'Voltage', 'mdi:flash'],
      ['temperature', 'Temperature', 'mdi:thermometer'],
    ]) {
      const id = packMetrics[suffix];
      if (id && states[id] && states[id].state !== 'unavailable') {
        title = states[id].attributes?.pack_label || title;
        entities.push({ entity: id, name: label, icon });
      }
    }
    if (entities.length > 0) {
      cards.push({
        type: 'entities',
        title,
        show_header_toggle: false,
        entities,
      });
    }
  }
  if (cards.length === 0) return null;
  return { type: 'vertical-stack', cards };
}

function _aemoSpike(e) {
  return {
    type: 'entities',
    title: 'AEMO Spike Monitor',
    show_header_toggle: false,
    entities: [
      { entity: e('aemo_price'), name: 'AEMO Price' },
      { entity: e('aemo_spike_status'), name: 'Spike Status' },
    ],
  };
}

function _flowPower(e, hasE) {
  const candidates = [
    ['flow_power_price', 'Import Price'],
    ['flow_power_export_price', 'Export Price'],
    ['flow_power_twap', 'TWAP 30-Day Average'],
    ['flow_power_network_tariff', 'Network Tariff'],
    ['fp_account_pea', 'Portal PEA'],
    ['fp_account_pea_30d', 'Portal PEA 30-Day'],
    ['fp_account_lwap', 'Portal LWAP'],
    ['fp_account_twap', 'Portal TWAP'],
    ['fp_account_dlf', 'DLF'],
    ['fp_account_avg_usage', 'Average Demand'],
    ['fp_account_max_usage', 'Max Demand'],
  ];
  const entities = candidates
    .filter(([key]) => !hasE || hasE(key))
    .map(([key, name]) => ({ entity: e(key), name }));
  if (entities.length === 0) return null;

  return {
    type: 'entities',
    title: 'Flow Power Pricing',
    show_header_toggle: false,
    entities,
  };
}

function _globirdProvider(findProviderSensor) {
  const candidates = [
    ['latest_data_status', 'Latest Data Status'],
    ['latest_data_date', 'Latest Data Date'],
    ['latest_day_usage', 'Latest Day Usage'],
    ['latest_day_solar_export', 'Latest Day Export'],
    ['latest_day_cost', 'Latest Day Cost'],
    ['balance', 'Balance'],
    ['latest_invoice', 'Latest Invoice'],
    ['zerohero_status', 'ZeroHero Status'],
    ['billing_period_cost', 'Billing Period Cost'],
    ['billing_period_days', 'Billing Period Days'],
    ['expected_month_cost', 'Expected Monthly Cost'],
  ];
  const entities = candidates
    .map(([suffix, name]) => {
      const entity = findProviderSensor('globird', suffix);
      return entity ? { entity, name } : null;
    })
    .filter(Boolean);
  if (entities.length === 0) return null;

  return {
    type: 'entities',
    title: 'GloBird Pricing',
    show_header_toggle: false,
    entities,
  };
}

function _covauProvider(findProviderSensor) {
  const candidates = [
    ['plan', 'SolarMax Plan'],
    ['free_import_remaining', 'Free Import Remaining'],
    ['premium_export_remaining', 'Premium Export Remaining'],
  ];
  const entities = candidates
    .map(([suffix, name]) => {
      const entity = findProviderSensor('covau', suffix);
      return entity ? { entity, name } : null;
    })
    .filter(Boolean);
  if (entities.length === 0) return null;
  return {
    type: 'entities',
    title: 'CovaU SolarMax',
    show_header_toggle: false,
    entities,
  };
}

function _networkExportEnvelope(entity) {
  return {
    type: 'entities',
    title: 'Grid Connection / Flexible Exports',
    show_header_toggle: false,
    entities: [
      { entity, name: 'Current Export Limit', icon: 'mdi:transmission-tower-export' },
      { type: 'attribute', entity, attribute: 'mode', name: 'Mode' },
      { type: 'attribute', entity, attribute: 'source_status', name: 'Source' },
      { type: 'attribute', entity, attribute: 'fallback_limit_w', name: 'Approved Fallback', suffix: ' W' },
      { type: 'attribute', entity, attribute: 'next_limit_w', name: 'Next Limit', suffix: ' W' },
      { type: 'attribute', entity, attribute: 'next_change_at', name: 'Next Change' },
      { type: 'attribute', entity, attribute: 'reason', name: 'Status' },
    ],
  };
}

// ─── Registration ────────────────────────────────────────────

// Finish-at entry for the classic layout when the board module cannot load.
// It uses standard HA services; no browser-mod/button-card scripting is needed.
class PowerSyncUntilControls extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: 'open' });
    this._until = '';
    this._pending = null;
    this._timer = null;
  }
  setConfig(config) { this._config = config; }
  getCardSize() { return 2; }
  set hass(hass) {
    const oldPower = this._hass?.states?.[this._config?.power_entity]?.state;
    if (oldPower !== hass.states?.[this._config?.power_entity]?.state || this._hass?.config?.time_zone !== hass.config?.time_zone) this._clear();
    this._hass = hass;
    if (!this._built) this._build();
    this._preview();
  }
  disconnectedCallback() { this._clear(); }
  _build() {
    this._built = true;
    this.shadowRoot.innerHTML = `<style>
      :host{display:block}ha-card{padding:16px}label{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px}
      input{font:inherit;color:var(--primary-text-color);background:var(--card-background-color);border:1px solid var(--divider-color);border-radius:8px;padding:8px;width:7em}
      .actions{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}button{font:inherit;color:var(--primary-text-color);background:var(--secondary-background-color);border:1px solid var(--divider-color);border-radius:8px;padding:10px;cursor:pointer}
      p{font-size:13px;color:var(--secondary-text-color);margin-bottom:0}
      </style><ha-card><label>Charge/discharge until <input type="text" maxlength="5" placeholder="HH:mm" aria-label="Finish time HH:mm"></label><p class="preview" role="status"></p><div class="actions"><button data-kind="charge">Charge until</button><button data-kind="discharge">Discharge until</button></div><p>Tap twice to confirm. Duration controls above still use minutes.</p></ha-card>`;
    this.shadowRoot.querySelector('input').addEventListener('input', e => { this._until = e.target.value; this._clear(); this._preview(); });
    this.shadowRoot.querySelectorAll('button').forEach(button => button.addEventListener('click', () => this._press(button.dataset.kind)));
  }
  _clear() {
    clearTimeout(this._timer);
    this._pending = null;
    this.shadowRoot?.querySelectorAll('button').forEach(button => { button.textContent = `${button.dataset.kind === 'charge' ? 'Charge' : 'Discharge'} until`; });
  }
  _preview() {
    const target = this.shadowRoot.querySelector('.preview');
    const zone = this._hass?.config?.time_zone;
    this._valid = false;
    if (!/^(?:[01][0-9]|2[0-3]):[0-5][0-9]$/.test(this._until) || !zone) { target.textContent = 'Enter HH:mm in Home Assistant’s timezone.'; return; }
    try {
      const clock = new Intl.DateTimeFormat('en-GB', {timeZone: zone, hour: '2-digit', minute: '2-digit', hourCycle: 'h23'});
      const day = new Intl.DateTimeFormat('en-CA', {timeZone: zone, year: 'numeric', month: '2-digit', day: '2-digit'});
      const now = Date.now();
      for (let at = (Math.floor(now / 60000) + 1) * 60000; at <= now + 48 * 3600000; at += 60000) {
        if (clock.format(at) !== this._until) continue;
        const minutes = Math.ceil((at - now) / 60000);
        if (minutes > 1440) { target.textContent = 'The next occurrence exceeds the 24-hour maximum.'; return; }
        this._valid = true;
        target.textContent = `Until ${this._until} ${day.format(at) === day.format(now) ? 'today' : 'tomorrow'} (${zone}; about ${minutes} min).`;
        return;
      }
    } catch (_) { target.textContent = 'Home Assistant timezone is unavailable.'; }
  }
  async _press(kind) {
    this._preview();
    if (!this._valid) { this._clear(); return; }
    const kw = Number(this._hass?.states?.[this._config?.power_entity]?.state);
    const data = { until: this._until };
    if (Number.isFinite(kw) && kw > 0) data.power_w = Math.round(kw * 1000);
    const token = JSON.stringify([kind, data, this._hass?.config?.time_zone, Math.floor(Date.now() / 60000)]);
    if (this._pending !== token) {
      this._clear();
      this._pending = token;
      this.shadowRoot.querySelector(`[data-kind="${kind}"]`).textContent = `Confirm ${kind} until ${this._until}`;
      this._timer = setTimeout(() => this._clear(), 5000);
      return;
    }
    this._clear();
    try {
      await this._hass.callService('power_sync', `force_${kind}`, data);
      this.shadowRoot.querySelector('.preview').textContent = `${kind === 'charge' ? 'Charge' : 'Discharge'} requested until ${this._until}.`;
    } catch (err) {
      this.shadowRoot.querySelector('.preview').textContent = err?.message || String(err);
    }
  }
}
if (!customElements.get('power-sync-until-controls')) customElements.define('power-sync-until-controls', PowerSyncUntilControls);

if (!customElements.get('ll-strategy-dashboard-power-sync-strategy')) {
  customElements.define('ll-strategy-dashboard-power-sync-strategy', PowerSyncStrategy);
}

// Native Amber controls use built-in HA cards and never send a watt target.
function _amberBatteryControls(e, findEntity, hass) {
  const status = hass.states[e('amber_override')];
  const entryId = status?.attributes?.entry_id;
  const buttons = [
    ['Charge (30 min)', 'force_charge', 'mdi:battery-arrow-down'],
    ['Export (30 min)', 'force_discharge', 'mdi:battery-arrow-up'],
    ['Preserve (30 min)', 'preserve_battery', 'mdi:battery-lock'],
    ['Self-consumption (30 min)', 'set_self_consumption', 'mdi:home-battery'],
    ['Cancel PowerSync override', 'restore_normal', 'mdi:stop-circle'],
  ].map(([name, service, icon]) => ({
    type: 'button', name, icon, show_state: false,
    tap_action: entryId ? {
      action: 'call-service', service: `power_sync.${service}`,
      service_data: { entry_id: entryId, source: 'manual', duration: 30 },
      confirmation: { text: `${name}?` },
    } : { action: 'none' },
  }));
  const entities = [e('amber_override'), e('amber_control_owner'), e('amber_command_status'), e('amber_power_state')];
  const smartShift = findEntity('switch', 'amber_smartshift');
  if (smartShift) entities.push(smartShift);
  return { type: 'vertical-stack', cards: [
    { type: 'markdown', content: '## Amber battery\nTimed mode control through Amber. Plan power is estimated; Amber selects the battery power. Smart Shift resumes when an override expires.' },
    { type: 'entities', title: 'Amber-reported status', show_header_toggle: false, entities },
    { type: 'grid', columns: 2, square: false, cards: buttons },
  ] };
}
