"""Focused tests for Insights routing simulator UI and monthly projection display."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from src.parsers.routing_simulator import list_simulation_models, simulate_model_routing


ROOT = Path(__file__).resolve().parents[1]
JS_DIR = ROOT / "src" / "static" / "js"
INDEX_HTML = ROOT / "src" / "templates" / "index.html"


NODE_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const [jsDir, scenario, fixturesJson] = process.argv.slice(1);
const fixtures = fixturesJson ? JSON.parse(fixturesJson) : {};

function makeDeferred() {
  let resolve;
  let reject;
  const promise = new Promise((done, fail) => { resolve = done; reject = fail; });
  return { promise, resolve, reject };
}

async function flushMicrotasks() {
  for (let i = 0; i < 12; i += 1) await Promise.resolve();
  await new Promise((resolve) => setImmediate(resolve));
  for (let i = 0; i < 8; i += 1) await Promise.resolve();
}

function makeElement(id, tag = 'div', extra = {}) {
  const attrs = {};
  const classes = new Set();
  const listeners = {};
  let inner = '';
  const el = {
    id,
    tagName: tag.toUpperCase(),
    dataset: {},
    style: {},
    children: [],
    isConnected: true,
    hidden: false,
    disabled: false,
    checked: true,
    value: '',
    textContent: '',
    clientWidth: 400,
    clientHeight: 200,
    offsetHeight: 20,
    tabIndex: 0,
    focused: false,
    parentElement: null,
    ownerDocument: null,
    get innerHTML() { return inner; },
    set innerHTML(val) {
      inner = String(val);
      if (!inner) el.children = [];
    },
    get options() {
      return el.children.filter((c) => c.tagName === 'OPTION');
    },
    classList: {
      add(...names) { names.forEach((n) => classes.add(n)); },
      remove(...names) { names.forEach((n) => classes.delete(n)); },
      contains(name) { return classes.has(name); },
      toggle(name, force) {
        if (force === undefined) {
          if (classes.has(name)) { classes.delete(name); return false; }
          classes.add(name); return true;
        }
        if (force) classes.add(name);
        else classes.delete(name);
        return Boolean(force);
      },
    },
    setAttribute(name, value) { attrs[name] = String(value); },
    getAttribute(name) { return Object.hasOwn(attrs, name) ? attrs[name] : null; },
    hasAttribute(name) { return Object.hasOwn(attrs, name); },
    removeAttribute(name) { delete attrs[name]; },
    addEventListener(type, fn) { (listeners[type] ||= []).push(fn); },
    removeEventListener(type, fn) {
      if (!listeners[type]) return;
      listeners[type] = listeners[type].filter((item) => item !== fn);
    },
    fire(type, event = {}) {
      const evt = { target: el, preventDefault() {}, ...event };
      for (const fn of (listeners[type] || [])) fn(evt);
    },
    dispatchEvent() {},
    closest(selector) {
      if (selector === '[hidden]') return el.hidden ? el : null;
      if (selector === '.readout__row') return el.parentElement;
      if (selector.startsWith('section')) return el.parentElement;
      if (selector === '[data-action="retry-options"]') {
        return el.dataset && el.dataset.action === 'retry-options' ? el : null;
      }
      return null;
    },
    querySelector(selector) {
      if (selector === '[data-role="estimate-coverage"]') {
        return el.children.find((c) => c.dataset?.role === 'estimate-coverage') || null;
      }
      return null;
    },
    querySelectorAll() { return []; },
    contains(other) { return el === other || el.children.includes(other); },
    append(...nodes) { nodes.forEach((n) => el.appendChild(n)); },
    appendChild(node) {
      if (node && typeof node === 'object') {
        node.parentElement = el;
        node.ownerDocument = el.ownerDocument;
        el.children.push(node);
      }
      return node;
    },
    replaceChildren(...nodes) {
      el.children = [];
      nodes.forEach((n) => el.appendChild(n));
    },
    remove() {
      if (el.parentElement && Array.isArray(el.parentElement.children)) {
        el.parentElement.children = el.parentElement.children.filter((c) => c !== el);
      }
    },
    focus() { el.focused = true; },
    getBoundingClientRect() { return { top: 0, bottom: 200, left: 0, right: 400, width: 400, height: 200 }; },
    getContext() {
      return {
        fillStyle: '#000000',
        clearRect() {}, fillRect() {}, beginPath() {}, closePath() {},
        moveTo() {}, lineTo() {}, fill() {}, stroke() {}, save() {}, restore() {},
        scale() {}, setTransform() {},
      };
    },
    ...extra,
  };
  return el;
}

function createHarness({ useLoader = false, restoredCapability = false } = {}) {
  const elements = {};
  const elementIds = [
    'topbar', 'tool-filter', 'range-control', 'range-popover', 'time-range-select',
    'custom-range-edit', 'custom-start-date', 'custom-end-date', 'custom-end-now-label',
    'custom-range-apply', 'auto-refresh-toggle', 'refresh-interval', 'refresh-btn',
    'theme-toggle', 'last-synced-badge', 'capture-status', 'store-health-banner',
    'meter-label', 'meter-split', 'card-spend-subtext', 'readout-burn', 'readout-tokens',
    'readout-rate', 'readout-calls', 'card-burn-subtext', 'card-tokens-subtext',
    'card-rate-subtext', 'card-calls-subtext', 'analytics-window-badge', 'analytics-call-count',
    'analytics-avg-cost', 'analytics-avg-tokens', 'analytics-monthly-projection',
    'analytics-projection-basis', 'analytics-peak-day-cost', 'analytics-peak-day-detail',
    'analytics-active-days', 'top-sessions-table-body', 'comparison-subtitle',
    'comparison-content', 'drivers-subtitle', 'drivers-content', 'unpriced-banner',
    'unpriced-summary-banner', 'model-ledger', 'models-count-badge', 'pricing-status',
    'models-table-body', 'sessions-count-badge', 'sessions-search', 'sessions-table-body',
    'sessions-note', 'sessions-pager', 'sessions-range', 'sessions-prev', 'sessions-next',
    'odo-total-cost', 'toast-container', 'daily-usage-heatmap', 'heatmap-legend',
    'heatmap-streak', 'heatmap-metric', 'skyline', 'skyline-toggle',
    'chart-daily', 'chart-cost-by-tool', 'chart-cache-trend', 'chart-hourly-activity',
    'sparkline-burn', 'sparkline-tokens', 'sparkline-calls', 'sparkline-haiku',
    'readout-haiku', 'card-haiku-subtext', 'haiku-breakdown', 'haiku-basis',
    'donut-title', 'donut-subtitle', 'tool-donut-center', 'tool-donut-legend',
    'panel-models', 'panel-sessions', 'panel-insights',
    'routing-simulator', 'routing-sim-toggle', 'routing-sim-panel', 'routing-sim-form',
    'routing-sim-source', 'routing-sim-role', 'routing-sim-destination',
    'routing-sim-calculate', 'routing-sim-status', 'routing-sim-benchmark-note',
    'routing-sim-error', 'routing-sim-results',
    'routing-sim-capability', 'routing-sim-capability-controls', 'routing-sim-capability-assumptions', 'routing-sim-cost-assumptions', 'routing-sim-source-effort',
    'routing-sim-capability-reason',
    'routing-sim-destination-effort', 'routing-sim-weight', 'routing-sim-weight-value',
  ];
  for (const id of elementIds) {
    const tag = id.endsWith('-source') || id.endsWith('-role') || id.endsWith('-destination')
      ? 'select'
      : id.endsWith('-form') ? 'form'
      : id.endsWith('-toggle') || id.endsWith('-calculate') ? 'button'
      : 'div';
    elements[id] = makeElement(id, tag);
  }
  elements['auto-refresh-toggle'].checked = false;
  elements['time-range-select'].value = 'month';
  elements['time-range-select'].options = [
    { value: 'month', textContent: 'This month' },
    { value: '30d', textContent: 'Past 30 days' },
    { value: '7d', textContent: 'Past 7 days' },
    { value: '24h', textContent: 'Past 24 hours' },
    { value: 'all', textContent: 'All time' },
    { value: 'custom', textContent: 'Custom range' },
  ];
  elements['panel-models'].hidden = false;
  elements['panel-sessions'].hidden = true;
  elements['panel-insights'].hidden = true;
  elements['routing-sim-panel'].hidden = true;
  elements['routing-sim-toggle'].setAttribute('aria-expanded', 'false');
  elements['routing-sim-role'].value = 'all';
  elements['routing-sim-capability'].checked = restoredCapability;
  elements['routing-sim-capability-controls'].hidden = true;
  elements['routing-sim-weight'].value = '60';
  const haikuRow = makeElement('haiku-row', 'div');
  elements['readout-haiku'].closest = (sel) => (sel === '.readout__row' ? haikuRow : null);

  const radios = ['all', 'codex', 'claude-code'].map((tool) => {
    const r = makeElement(`radio-${tool}`, 'button');
    r.setAttribute('data-tool', tool);
    r.setAttribute('aria-checked', tool === 'all' ? 'true' : 'false');
    return r;
  });
  elements['tool-filter'].querySelectorAll = () => radios;

  const tabs = ['models', 'sessions', 'insights'].map((name) => {
    const t = makeElement(`tab-${name}`, 'button');
    t.setAttribute('aria-controls', `panel-${name}`);
    t.setAttribute('aria-selected', name === 'models' ? 'true' : 'false');
    return t;
  });

  const metricButtons = ['cost', 'tokens', 'calls'].map((metric) => makeElement(`hm-${metric}`, 'button', { dataset: { metric } }));
  elements['heatmap-metric'].querySelectorAll = () => metricButtons;
  const splitButtons = ['cost-tool', 'tokens-tool', 'tokens-model'].map((mode) => makeElement(`sp-${mode}`, 'button', { dataset: { mode } }));
  elements['split-mode'] = makeElement('split-mode', 'div', { querySelectorAll: () => splitButtons, contains: () => false });
  const basisButtons = ['include', 'exclude'].map((basis) => makeElement(`hb-${basis}`, 'button', { dataset: { basis } }));
  elements['haiku-basis'].querySelectorAll = () => basisButtons;

  const docListeners = {};
  const fetchCalls = [];
  const injectedScripts = [];
  const timers = new Map();
  let nextTimerId = 1;

  class Chart {
    static defaults = {
      font: {}, plugins: { legend: {}, tooltip: {} }, elements: { line: {} },
      transitions: { active: { animation: {} } }, animation: {},
    };
    static getChart() {}
    constructor(canvas, config) {
      Object.assign(this, { canvas, config, data: config.data, options: config.options, ctx: {} });
    }
    stop() {}
    update() {}
    getDatasetMeta() { return { data: [] }; }
  }
  class RollingOdometer {
    boot() {}
    update() {}
  }

  const headEl = makeElement('head', 'head');
  const bodyEl = makeElement('body', 'body');
  const origHeadAppend = headEl.appendChild.bind(headEl);
  headEl.appendChild = (node) => {
    if (node && node.tagName === 'SCRIPT') injectedScripts.push(node);
    return origHeadAppend(node);
  };
  const document = {
    readyState: 'loading',
    documentElement: makeElement('html', 'html'),
    head: headEl,
    body: bodyEl,
    activeElement: null,
    addEventListener(type, fn) { (docListeners[type] ||= []).push(fn); },
    getElementById: (id) => elements[id] || null,
    querySelector: (sel) => {
      const m = /^script\[src="([^"]+)"\]$/.exec(String(sel || ''));
      if (m) {
        return headEl.children.find((c) => c.tagName === 'SCRIPT' && c.src === m[1]) || null;
      }
      return null;
    },
    querySelectorAll: (sel) => (sel === '.details-tab' ? tabs : []),
    createElement(tag) {
      const node = makeElement(`created-${tag}`, tag);
      node.ownerDocument = document;
      return node;
    },
    dispatchEvent() {},
  };
  headEl.ownerDocument = document;
  bodyEl.ownerDocument = document;
  for (const el of Object.values(elements)) el.ownerDocument = document;

  const sandbox = {
    console,
    Promise,
    URLSearchParams,
    Intl,
    AbortController,
    Date,
    Math,
    Number,
    JSON,
    Map,
    Set,
    Array,
    Object,
    String,
    Boolean,
    Error,
    CustomEvent: class CustomEvent { constructor(type, init = {}) { this.type = type; this.detail = init.detail; } },
    KeyboardEvent: class KeyboardEvent { constructor(type, init = {}) { this.type = type; Object.assign(this, init); } },
    performance: { now: () => Date.now() },
    Chart,
    RollingOdometer,
    getComputedStyle: () => ({ getPropertyValue: () => '#ffffff' }),
    setTimeout(callback, delay) {
      const id = nextTimerId++;
      timers.set(id, { callback, delay });
      return id;
    },
    clearTimeout(id) { timers.delete(id); },
    setInterval,
    clearInterval,
    fetch(url, init = {}) {
      const d = makeDeferred();
      const entry = {
        url: String(url),
        signal: init.signal || null,
        aborted: Boolean(init.signal && init.signal.aborted),
        settled: false,
        resolveJson(payload, { status = 200, etag = null } = {}) {
          entry.settled = true;
          const body = JSON.stringify(payload);
          d.resolve({
            ok: status >= 200 && status < 300,
            status,
            statusText: status === 200 ? 'OK' : 'Error',
            headers: { get: (name) => (name.toLowerCase() === 'etag' ? etag : null) },
            text: async () => body,
            json: async () => payload,
          });
        },
        resolveHttpError(status = 500, body = 'Server Error') {
          entry.settled = true;
          const text = typeof body === 'string' ? body : JSON.stringify(body);
          d.resolve({
            ok: false,
            status,
            statusText: 'Error',
            headers: { get: () => null },
            text: async () => text,
          });
        },
        reject(err) { entry.settled = true; d.reject(err); },
      };
      if (init.signal) {
        init.signal.addEventListener('abort', () => {
          entry.aborted = true;
          const abortErr = new Error('Aborted');
          abortErr.name = 'AbortError';
          d.reject(abortErr);
        });
      }
      fetchCalls.push(entry);
      return d.promise;
    },
  };

  const window = {
    innerWidth: 1200,
    innerHeight: 800,
    scrollY: 0,
    console,
    matchMedia: () => ({ matches: false, addEventListener() {}, addListener() {} }),
    addEventListener() {},
    requestIdleCallback(cb) { cb(); },
    requestAnimationFrame(cb) { cb(); return 1; },
    cancelAnimationFrame() {},
    setTimeout: sandbox.setTimeout,
    clearTimeout: sandbox.clearTimeout,
    PageActivity: { isActive: () => true, onChange: () => () => {} },
    DashboardMilestones: { update() {} },
    DashboardReceipt: { update() {} },
    DashboardTables: { renderModelLedger() {}, renderModelTable() {}, renderSessionsTable() {} },
  };
  sandbox.window = window;
  sandbox.document = document;
  vm.createContext(sandbox);

  const scripts = [
    'utils', 'api', 'analytics', 'sparklines', 'charts', 'skyline', 'linked',
    useLoader ? 'routing-simulator-loader' : 'routing-simulator',
    'dashboard',
  ];
  for (const name of scripts) {
    vm.runInContext(fs.readFileSync(`${jsDir}/${name}.js`, 'utf8'), sandbox, { filename: `${name}.js` });
  }

  return {
    window,
    elements,
    radios,
    tabs,
    fetchCalls,
    injectedScripts,
    flushMicrotasks,
    loadInjectedScript(script) {
      assert.equal(script.src, '/static/js/routing-simulator.js');
      vm.runInContext(fs.readFileSync(`${jsDir}/routing-simulator.js`, 'utf8'), sandbox, { filename: 'routing-simulator.js' });
      if (typeof script.onload === 'function') script.onload();
    },
    failInjectedScript(script) {
      if (typeof script.onerror === 'function') script.onerror();
    },
    async start() {
      for (const fn of (docListeners.DOMContentLoaded || [])) fn();
      await flushMicrotasks();
    },
    openTab(index) {
      tabs[index].fire('click');
    },
    simCalls() {
      return fetchCalls.filter((c) => c.url.startsWith('/api/routing-simulation'));
    },
    usageCalls() {
      return fetchCalls.filter((c) => c.url.startsWith('/api/usage'));
    },
  };
}

function makeUsagePayload(analyticsOverrides = {}) {
  return {
    timezone: 'UTC',
    summary: {
      total_tokens: 1500,
      call_count: 5,
      session_count: 2,
      unpriced_model_count: 0,
      cost_cached_usd: 12.5,
      cost_uncached_usd: 15.0,
      savings_usd: 2.5,
      cost_split_usd: { input: 5.0, cache_read: 1.5, cache_write: 0, output: 6.0 },
    },
    models: [
      {
        key: 'claude|Claude Opus 4.6',
        tool: 'claude-code',
        provider: 'claude',
        model: 'Claude Opus 4.6',
        canonical_model: 'Claude Opus 4.6',
        total_tokens: 1500,
        uncached_input: 1000,
        cached_input: 300,
        output: 200,
        call_count: 5,
        est_cost_cached_usd: 12.5,
        cost_cached_usd: 12.5,
      },
    ],
    tool_costs: [{ tool: 'claude-code', cost_cached_usd: 12.5, total_tokens: 1500 }],
    timeline: [{ date: '2026-12-05', total_tokens: 1500, call_count: 5, cost_cached_usd: 12.5, cached_input: 300 }],
    timeline_by_model: { 'claude|Claude Opus 4.6': [{ total_tokens: 1500, call_count: 5, cost_cached_usd: 12.5, cached_input: 300 }] },
    timeline_by_tool: { 'claude-code': [{ total_tokens: 1500, call_count: 5, cost_cached_usd: 12.5, cached_input: 300 }] },
    hourly_timeline: Array.from({ length: 24 }, (_, hour) => ({
      hour, label: `${String(hour).padStart(2, '0')}:00`, total_tokens: hour === 10 ? 1500 : 0, call_count: hour === 10 ? 5 : 0, cost_cached_usd: hour === 10 ? 12.5 : 0,
    })),
    model_index: { 'claude|Claude Opus 4.6': { tool: 'claude-code', model: 'Claude Opus 4.6' } },
    unpriced_models: [],
    analytics: {
      active_days: 1,
      avg_cost_per_session_usd: 6.25,
      avg_tokens_per_session: 750,
      projected_30d_usd: 60.0,
      monthly_projection_usd: 62.0,
      projection_basis: 'current_month_run_rate',
      projection_days: 31,
      peak_day: { date: '2026-12-05', call_count: 5, cost_cached_usd: 12.5 },
      top_sessions: [],
      comparison: null,
      ...analyticsOverrides,
    },
    pricing: {
      'Claude Opus 4.6': { uncached_input: 5, cached_input: 0.5, output: 25 },
      __meta__: { source: 'litellm', stale: false, fetched_at: '2026-12-06T00:00:00Z' },
    },
    store: { database_exists: true, readable: true, providers: {} },
  };
}

function makeOptionsPayload(overrides = {}) {
  return {
    source_models: [
      {
        key: 'claude|Claude Opus 4.6',
        provider: 'claude',
        canonical_model: 'Claude Opus 4.6',
        pricing_status: 'known',
        priced: true,
        total_tokens: 1200000,
        call_count: 10,
        roles: ['driver', 'subagent'],
      },
      {
        key: 'unknown|partner-custom-v1',
        provider: null,
        canonical_model: 'partner-custom-v1',
        pricing_status: 'unknown',
        priced: false,
        total_tokens: 500000,
        call_count: 3,
        roles: ['driver'],
      },
    ],
    destination_models: [
      {
        key: 'claude|Claude Sonnet 4.6',
        provider: 'claude',
        canonical_model: 'Claude Sonnet 4.6',
        rates: { uncached_input: 3.0, cached_input: 0.3, output: 15.0 },
        has_off_peak: false,
      },
      {
        key: 'deepseek|deepseek-v4-flash',
        provider: 'deepseek',
        canonical_model: 'deepseek-v4-flash',
        rates: { uncached_input: 0.3, cached_input: 0.03, output: 0.6 },
        has_off_peak: true,
      },
    ],
    ...overrides,
  };
}

async function scenarioLazyLoadAndSavings() {
  const h = createHarness();
  await h.start();

  // Initial load must NOT call /api/routing-simulation.
  assert.equal(h.usageCalls().length, 1);
  assert.equal(h.simCalls().length, 0);
  h.usageCalls()[0].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  assert.equal(h.simCalls().length, 0);

  // Opening Insights while simulator is collapsed must STILL NOT call /api/routing-simulation.
  h.openTab(2);
  await h.flushMicrotasks();
  assert.equal(h.simCalls().length, 0);
  assert.equal(h.elements['routing-sim-toggle'].getAttribute('aria-expanded'), 'false');
  assert.equal(h.elements['routing-sim-panel'].hidden, true);

  // Expanding simulator triggers lazy options fetch using active dashboard filters.
  h.elements['routing-sim-toggle'].fire('click');
  assert.equal(h.elements['routing-sim-toggle'].getAttribute('aria-expanded'), 'true');
  assert.equal(h.elements['routing-sim-panel'].hidden, false);
  assert.equal(h.simCalls().length, 1);
  assert.equal(h.simCalls()[0].url, '/api/routing-simulation?tool=all&time_range=month');
  assert.equal(h.elements['routing-sim-status'].hidden, false);
  assert.equal(h.elements['routing-sim-source'].disabled, true);

  h.simCalls()[0].resolveJson(makeOptionsPayload());
  await h.flushMicrotasks();

  assert.equal(h.elements['routing-sim-status'].hidden, true);
  assert.equal(h.elements['routing-sim-source'].disabled, false);
  assert.equal(h.elements['routing-sim-role'].disabled, false);
  assert.equal(h.elements['routing-sim-destination'].disabled, false);
  assert.equal(h.elements['routing-sim-calculate'].disabled, false);

  const sourceValues = h.elements['routing-sim-source'].options.map((o) => o.value);
  assert.deepEqual(sourceValues, ['', 'claude|Claude Opus 4.6', 'partner-custom-v1']);
  const destValues = h.elements['routing-sim-destination'].options.map((o) => o.value);
  assert.deepEqual(destValues, ['', 'claude|Claude Sonnet 4.6', 'deepseek|deepseek-v4-flash']);

  // Select source, role=driver, destination and calculate.
  h.elements['routing-sim-source'].value = 'claude|Claude Opus 4.6';
  h.elements['routing-sim-source'].fire('change');
  h.elements['routing-sim-role'].value = 'driver';
  h.elements['routing-sim-role'].fire('change');
  h.elements['routing-sim-destination'].value = 'claude|Claude Sonnet 4.6';
  h.elements['routing-sim-destination'].fire('change');
  h.elements['routing-sim-form'].fire('submit');

  assert.equal(h.simCalls().length, 2);
  const calcUrl = new URL('http://localhost' + h.simCalls()[1].url);
  assert.equal(calcUrl.pathname, '/api/routing-simulation');
  assert.equal(calcUrl.searchParams.get('tool'), 'all');
  assert.equal(calcUrl.searchParams.get('time_range'), 'month');
  assert.equal(calcUrl.searchParams.get('source_model'), 'claude|Claude Opus 4.6');
  assert.equal(calcUrl.searchParams.get('destination_model'), 'claude|Claude Sonnet 4.6');
  assert.equal(calcUrl.searchParams.get('role'), 'driver');

  h.simCalls()[1].resolveJson({
    ok: true,
    status: 'partial',
    reasons: ['unknown_price'],
    role: 'driver',
    source: { input_model: 'claude|Claude Opus 4.6', provider: 'claude', canonical_model: 'Claude Opus 4.6', pricing_status: 'known' },
    destination: { input_model: 'claude|Claude Sonnet 4.6', provider: 'claude', canonical_model: 'Claude Sonnet 4.6', pricing_status: 'known' },
    is_identity: false,
    lineage_available: true,
    data_source: 'sessions',
    baseline_cost_usd: 11.6,
    simulated_cost_usd: 7.6,
    cost_delta_usd: -4.0,
    savings_usd: 4.0,
    savings_pct: 34.48,
    cost_change_pct: -34.48,
    routed: {
      session_count: 1,
      call_count: 1,
      total_tokens: 1200000,
      cache_hit_rate: 25.0,
      baseline_cost_usd: 10.0,
      simulated_cost_usd: 6.0,
      savings_usd: 4.0,
      savings_pct: 40.0,
    },
    untouched: {
      session_count: 2,
      call_count: 2,
      total_tokens: 2600000,
      cost_usd: 1.6,
    },
    excluded: {
      session_count: 1,
      call_count: 3,
      total_tokens: 500000,
      by_reason: { unknown_price: { session_count: 1, call_count: 3, total_tokens: 500000 } },
      models: ['<img src=x onerror=alert(1)>'],
    },
    cost_complete: false,
  });
  await h.flushMicrotasks();

  const html = h.elements['routing-sim-results'].innerHTML;
  assert.equal(h.elements['routing-sim-results'].hidden, false);
  assert.match(html, /\$11\.60/);
  assert.match(html, /\$7\.60/);
  assert.match(html, /\+\$4\.00/);
  assert.match(html, /\+34\.5%/);
  assert.match(html, /Estimated savings/);
  assert.match(html, /Routed \(Driver\)/);
  assert.match(html, /1\.2M \(25\.0%\)/);
  assert.match(html, /Excluded 500\.0K tokens across 3 calls \(1 session\)/);
  assert.match(html, /missing catalog rate/);
  assert.doesNotMatch(html, /<img src=x/);
  assert.match(html, /&lt;img src=x onerror=alert\(1\)&gt;/);

  // Escape collapses panel and focuses toggle.
  h.elements['routing-sim-panel'].fire('keydown', { key: 'Escape' });
  assert.equal(h.elements['routing-sim-panel'].hidden, true);
  assert.equal(h.elements['routing-sim-toggle'].getAttribute('aria-expanded'), 'false');
  assert.equal(h.elements['routing-sim-toggle'].focused, true);
}

async function scenarioIncreasedCostAndIdentity() {
  const h = createHarness();
  await h.start();
  h.usageCalls()[0].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();

  h.openTab(2);
  h.elements['routing-sim-toggle'].fire('click');
  await h.flushMicrotasks();
  h.simCalls()[0].resolveJson(makeOptionsPayload({
    source_models: [
      { key: 'codex|gpt-6-luna', provider: 'codex', canonical_model: 'gpt-6-luna', pricing_status: 'known', priced: true, total_tokens: 2000000, call_count: 2, roles: ['driver'] },
    ],
    destination_models: [
      { key: 'claude|Claude Opus 4.6', provider: 'claude', canonical_model: 'Claude Opus 4.6', rates: { uncached_input: 5, cached_input: 0.5, output: 25 }, has_off_peak: false },
      { key: 'codex|gpt-6-luna', provider: 'codex', canonical_model: 'gpt-6-luna', rates: { uncached_input: 0.1, cached_input: 0.01, output: 0.5 }, has_off_peak: false },
    ],
  }));
  await h.flushMicrotasks();

  h.elements['routing-sim-source'].value = 'codex|gpt-6-luna';
  h.elements['routing-sim-destination'].value = 'claude|Claude Opus 4.6';
  h.elements['routing-sim-form'].fire('submit');
  h.simCalls()[1].resolveJson({
    ok: true,
    status: 'ok',
    reasons: [],
    role: 'all',
    source: { input_model: 'codex|gpt-6-luna', provider: 'codex', canonical_model: 'gpt-6-luna', pricing_status: 'known' },
    destination: { input_model: 'claude|Claude Opus 4.6', provider: 'claude', canonical_model: 'Claude Opus 4.6', pricing_status: 'known' },
    is_identity: false,
    baseline_cost_usd: 0.6,
    simulated_cost_usd: 30.0,
    cost_delta_usd: 29.4,
    savings_usd: -29.4,
    savings_pct: -4900.0,
    cost_change_pct: 4900.0,
    routed: { session_count: 1, call_count: 2, total_tokens: 2000000, cache_hit_rate: 0.0, baseline_cost_usd: 0.6, simulated_cost_usd: 30.0, savings_usd: -29.4, savings_pct: -4900.0 },
    untouched: { session_count: 0, call_count: 0, total_tokens: 0, cost_usd: 0.0 },
    excluded: { session_count: 0, call_count: 0, total_tokens: 0, by_reason: {}, models: [] },
    cost_complete: true,
  });
  await h.flushMicrotasks();

  const incHtml = h.elements['routing-sim-results'].innerHTML;
  assert.match(incHtml, /Cost increase/);
  assert.match(incHtml, /cell-negative/);
  assert.match(incHtml, /\$0\.60/);
  assert.match(incHtml, /\$30\.00/);
  assert.match(incHtml, /−\$29\.40/);
  assert.match(incHtml, /−4900\.0%/);
  assert.match(incHtml, /Repricing increases total spend by \+\$29\.40/);

  // Identity routing & zero baseline n/a % check
  h.elements['routing-sim-destination'].value = 'codex|gpt-6-luna';
  h.elements['routing-sim-destination'].fire('change');
  assert.equal(h.elements['routing-sim-results'].hidden, true);
  h.elements['routing-sim-form'].fire('submit');
  h.simCalls()[2].resolveJson({
    ok: true,
    status: 'ok',
    reasons: [],
    role: 'all',
    source: { canonical_model: 'gpt-6-luna' },
    destination: { canonical_model: 'gpt-6-luna' },
    is_identity: true,
    baseline_cost_usd: 0.0,
    simulated_cost_usd: 0.0,
    cost_delta_usd: 0.0,
    savings_usd: 0.0,
    savings_pct: null,
    cost_change_pct: null,
    routed: { session_count: 1, call_count: 1, total_tokens: 0, cache_hit_rate: 0.0, baseline_cost_usd: 0.0, simulated_cost_usd: 0.0, savings_usd: 0.0, savings_pct: null },
    untouched: { session_count: 0, call_count: 0, total_tokens: 0, cost_usd: 0.0 },
    excluded: { session_count: 0, call_count: 0, total_tokens: 0, by_reason: {}, models: [] },
    cost_complete: true,
  });
  await h.flushMicrotasks();
  const idHtml = h.elements['routing-sim-results'].innerHTML;
  assert.match(idHtml, /Same model selected — spend unchanged/);
  assert.match(idHtml, /\(n\/a\)/);
}

async function scenarioResetsStaleFilterChangesAndErrors() {
  const h = createHarness();
  await h.start();
  h.usageCalls()[0].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();

  // Open Insights & expand simulator; first options call fails with HTTP 500 -> Retry succeeds.
  h.openTab(2);
  h.elements['routing-sim-toggle'].fire('click');
  assert.equal(h.simCalls().length, 1);
  h.simCalls()[0].resolveHttpError(500, JSON.stringify({ detail: 'store offline' }));
  await h.flushMicrotasks();
  assert.equal(h.elements['routing-sim-error'].hidden, false);
  assert.match(h.elements['routing-sim-error'].innerHTML, /store offline/);
  assert.match(h.elements['routing-sim-error'].innerHTML, /data-action="retry-options"/);

  // Click Retry -> reloads options.
  const retryBtn = makeElement('retry', 'button', { dataset: { action: 'retry-options' } });
  h.elements['routing-sim-error'].fire('click', { target: retryBtn });
  assert.equal(h.simCalls().length, 2);
  h.simCalls()[1].resolveJson(makeOptionsPayload());
  await h.flushMicrotasks();
  assert.equal(h.elements['routing-sim-error'].hidden, true);

  // Local validation: submit without selecting source or destination -> no fetch.
  h.elements['routing-sim-form'].fire('submit');
  assert.equal(h.simCalls().length, 2);
  assert.equal(h.elements['routing-sim-error'].hidden, false);
  assert.match(h.elements['routing-sim-error'].innerHTML, /Select a source model/);

  // Select source & destination, fire calc #1, then change destination & fire calc #2; resolve #1 late -> discarded!
  h.elements['routing-sim-source'].value = 'claude|Claude Opus 4.6';
  h.elements['routing-sim-destination'].value = 'claude|Claude Sonnet 4.6';
  h.elements['routing-sim-form'].fire('submit');
  assert.equal(h.simCalls().length, 3);
  const staleCalc = h.simCalls()[2];

  h.elements['routing-sim-destination'].value = 'deepseek|deepseek-v4-flash';
  h.elements['routing-sim-destination'].fire('change');
  assert.equal(staleCalc.aborted, true);
  h.elements['routing-sim-form'].fire('submit');
  assert.equal(h.simCalls().length, 4);

  // Resolve staleCalc with bogus data manually (ignoring abort) -> must be discarded!
  staleCalc.resolveJson({
    ok: true, status: 'ok', baseline_cost_usd: 999.0, simulated_cost_usd: 1.0, savings_usd: 998.0, savings_pct: 99.9,
    routed: { session_count: 1, call_count: 1, total_tokens: 1, cache_hit_rate: 0, baseline_cost_usd: 999.0, simulated_cost_usd: 1.0, savings_usd: 998.0, savings_pct: 99.9 },
    untouched: { session_count: 0, call_count: 0, total_tokens: 0, cost_usd: 0 },
    excluded: { session_count: 0, call_count: 0, total_tokens: 0, by_reason: {}, models: [] },
    cost_complete: true,
  });
  await h.flushMicrotasks();
  assert.equal(h.elements['routing-sim-results'].hidden, true);

  // Resolve calc #2 with insufficient_input error -> displays mapped reason.
  h.simCalls()[3].resolveJson({
    ok: false,
    status: 'insufficient_input',
    reasons: ['missing_lineage'],
    excluded: { session_count: 1, call_count: 1, total_tokens: 1000, by_reason: { missing_lineage: { total_tokens: 1000 } }, models: [] },
  });
  await h.flushMicrotasks();
  assert.equal(h.elements['routing-sim-error'].hidden, false);
  assert.match(h.elements['routing-sim-error'].innerHTML, /lineage is unavailable/i);
  assert.equal(h.elements['routing-sim-results'].hidden, false);
  assert.match(h.elements['routing-sim-results'].innerHTML, /missing session lineage/);

  // Filter change: switch tool to codex while simulator is expanded -> aborts, resets, fetches codex options!
  h.radios[1].fire('click');
  assert.equal(h.usageCalls().length, 2);
  h.usageCalls()[1].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  assert.equal(h.simCalls().length, 5);
  assert.equal(h.simCalls()[4].url, '/api/routing-simulation?tool=codex&time_range=month');
  assert.equal(h.elements['routing-sim-results'].hidden, true);
  assert.equal(h.elements['routing-sim-error'].hidden, true);

  // Empty source_models -> clean no-data state with disabled controls.
  h.simCalls()[4].resolveJson({ source_models: [], destination_models: makeOptionsPayload().destination_models });
  await h.flushMicrotasks();
  assert.equal(h.elements['routing-sim-status'].hidden, false);
  assert.match(h.elements['routing-sim-status'].textContent, /No model usage recorded/);
  assert.equal(h.elements['routing-sim-source'].disabled, true);
  assert.equal(h.elements['routing-sim-calculate'].disabled, true);

  // Switch back to Models tab, apply custom range -> must NOT fetch simulator until Insights re-opens!
  h.openTab(0);
  h.elements['custom-start-date'].value = '2026-12-01';
  h.elements['custom-end-date'].value = '2026-12-10';
  h.elements['custom-range-apply'].fire('click');
  assert.equal(h.usageCalls().length, 3);
  h.usageCalls()[2].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  assert.equal(h.simCalls().length, 5);

  // Re-open Insights -> lazy-loads simulator with custom start & end params.
  h.openTab(2);
  await h.flushMicrotasks();
  assert.equal(h.simCalls().length, 6);
  const customUrl = new URL('http://localhost' + h.simCalls()[5].url);
  assert.equal(customUrl.searchParams.get('tool'), 'codex');
  assert.equal(customUrl.searchParams.get('time_range'), 'custom');
  assert.equal(customUrl.searchParams.get('start'), '2026-12-01');
  assert.equal(customUrl.searchParams.get('end'), '2026-12-10');

  // Resolve custom options, run a simulation returning no_matching_usage.
  h.simCalls()[5].resolveJson(makeOptionsPayload());
  await h.flushMicrotasks();
  h.elements['routing-sim-source'].value = 'claude|Claude Opus 4.6';
  h.elements['routing-sim-role'].value = 'subagent';
  h.elements['routing-sim-destination'].value = 'claude|Claude Sonnet 4.6';
  h.elements['routing-sim-form'].fire('submit');
  assert.equal(h.simCalls().length, 7);
  h.simCalls()[6].resolveJson({
    ok: true,
    status: 'no_matching_usage',
    reasons: ['no_matching_usage'],
    role: 'subagent',
    source: { canonical_model: 'Claude Opus 4.6' },
    destination: { canonical_model: 'Claude Sonnet 4.6' },
    baseline_cost_usd: 5.0,
    simulated_cost_usd: 5.0,
    savings_usd: 0.0,
    savings_pct: 0.0,
    routed: { session_count: 0, call_count: 0, total_tokens: 0, cache_hit_rate: 0, baseline_cost_usd: 0, simulated_cost_usd: 0, savings_usd: 0, savings_pct: null },
    untouched: { session_count: 1, call_count: 1, total_tokens: 1000000, cost_usd: 5.0 },
    excluded: { session_count: 0, call_count: 0, total_tokens: 0, by_reason: {}, models: [] },
    cost_complete: true,
  });
  await h.flushMicrotasks();
  assert.match(h.elements['routing-sim-results'].innerHTML, /No matching usage for Claude Opus 4\.6 \(Subagent\)/);
  assert.match(h.elements['routing-sim-results'].innerHTML, /Untouched view spend remains \$5\.00/);
}

async function scenarioMonthlyAndLegacyProjection() {
  const h = createHarness();
  await h.start();

  // 1. Month range with monthly_projection_usd !== projected_30d_usd and projection_days=31
  assert.match(h.usageCalls()[0].url, /time_range=month/);
  const stage1 = makeUsagePayload({
    projected_30d_usd: 60.0,
    monthly_projection_usd: 62.0,
    projection_basis: 'current_month_run_rate',
    projection_days: 31,
  });
  stage1.deferred = ['comparison', 'heatmap'];
  h.usageCalls()[0].resolveJson(stage1, { etag: '"m-1"' });
  await h.flushMicrotasks();
  assert.equal(h.elements['readout-burn'].textContent, '$62.00');
  assert.equal(h.elements['analytics-monthly-projection'].textContent, '$62.00');
  assert.equal(h.elements['analytics-projection-basis'].textContent, 'Current-month daily average × 31');

  // Stage-2 heatmap updates month projection_days=28 (e.g. Feb)
  assert.equal(h.usageCalls().length, 2);
  const stage2 = makeUsagePayload({
    projected_30d_usd: 60.0,
    monthly_projection_usd: 56.0,
    projection_basis: 'current_month_run_rate',
    projection_days: 28,
  });
  stage2.heatmap_daily = [
    { date: '2026-12-05', total_tokens: 1500, call_count: 5, cost_cached_usd: 12.5, cached_input: 300 },
  ];
  stage2.heatmap_by_model = {
    'claude|Claude Opus 4.6': [{ total_tokens: 1500, call_count: 5, cost_cached_usd: 12.5, cached_input: 300 }],
  };
  stage2.heatmap_by_tool = {
    'claude-code': [{ total_tokens: 1500, call_count: 5, cost_cached_usd: 12.5, cached_input: 300 }],
  };
  h.usageCalls()[1].resolveJson(stage2, { etag: '"m-2"' });
  await h.flushMicrotasks();
  assert.equal(h.elements['readout-burn'].textContent, '$56.00');
  assert.equal(h.elements['analytics-monthly-projection'].textContent, '$56.00');
  assert.equal(h.elements['analytics-projection-basis'].textContent, 'Current-month daily average × 28');

  // 2. Non-month range (7d) preserves projected_30d_usd and × 30 even if monthly_projection_usd / projection_days differ
  h.elements['time-range-select'].value = '7d';
  h.elements['time-range-select'].fire('change', { target: h.elements['time-range-select'] });
  await h.flushMicrotasks();
  const call7d = h.usageCalls().at(-1);
  assert.match(call7d.url, /time_range=7d/);
  call7d.resolveJson(
    makeUsagePayload({
      projected_30d_usd: 45.0,
      monthly_projection_usd: 46.5,
      projection_basis: '7d_run_rate',
      projection_days: 31,
    }),
  );
  await h.flushMicrotasks();
  assert.equal(h.elements['readout-burn'].textContent, '$45.00');
  assert.equal(h.elements['analytics-monthly-projection'].textContent, '$45.00');
  assert.equal(h.elements['analytics-projection-basis'].textContent, '7-day daily average × 30');

  // 3. Legacy month payload (no monthly_projection_usd, no projection_days) falls back to projected_30d_usd & × 30
  h.elements['time-range-select'].value = 'month';
  h.elements['time-range-select'].fire('change', { target: h.elements['time-range-select'] });
  await h.flushMicrotasks();
  const legacyCall = h.usageCalls().at(-1);
  const legacyPayload = makeUsagePayload();
  delete legacyPayload.analytics.monthly_projection_usd;
  delete legacyPayload.analytics.projection_days;
  legacyPayload.analytics.projected_30d_usd = 75.0;
  legacyPayload.analytics.projection_basis = 'current_month_run_rate';
  legacyCall.resolveJson(legacyPayload);
  await h.flushMicrotasks();
  assert.equal(h.elements['readout-burn'].textContent, '$75.00');
  assert.equal(h.elements['analytics-monthly-projection'].textContent, '$75.00');
  assert.equal(h.elements['analytics-projection-basis'].textContent, 'Current-month daily average × 30');
}

async function scenarioUnpricedSourceAndObservedOnlyOptions() {
  const h = createHarness();
  await h.start();
  h.usageCalls()[0].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  h.openTab(2);
  h.elements['routing-sim-toggle'].fire('click');
  await h.flushMicrotasks();
  const F = fixtures;
  h.simCalls()[0].resolveJson(F.options);
  await h.flushMicrotasks();

  const RAW_CODES = /unknown_price|unknown_source_price|unknown_lineage|no_matching_usage|missing_lineage/;
  const SELECTED = { unpriced: 'antigravity|gemini-default', opus: 'claude|Claude Opus 4.6' };
  async function run(source, role, payload) {
    h.elements['routing-sim-source'].value = source;
    h.elements['routing-sim-role'].value = role;
    h.elements['routing-sim-destination'].value = 'claude|Claude Sonnet 4.6';
    h.elements['routing-sim-form'].fire('submit');
    h.simCalls()[h.simCalls().length - 1].resolveJson(payload);
    await h.flushMicrotasks();
    return {
      html: h.elements['routing-sim-results'].innerHTML,
      error: h.elements['routing-sim-error'].hidden ? '' : h.elements['routing-sim-error'].innerHTML,
    };
  }
  const gemini = F.options.source_models.find((item) => item.canonical_model === 'gemini-default');
  assert.equal(gemini.key, SELECTED.unpriced);
  assert.equal(gemini.priced, false);

  // Unpriced source with no reported cost, selected via the provider-qualified key (what the UI sends).
  assert.equal(F.unpriced_qualified_all.status, 'insufficient_input');
  assert.deepEqual(F.unpriced_qualified_all.reasons, ['unknown_source_price']);
  for (const [name, role] of [['unpriced_qualified_all', 'all'], ['unpriced_qualified_driver', 'driver']]) {
    const out = await run(SELECTED.unpriced, role, F[name]);
    assert.match(out.error, /no catalog rate and no reported cost, so savings cannot be estimated/);
    assert.doesNotMatch(out.html + out.error, /No matching usage|Estimated savings|Cost increase/);
    assert.doesNotMatch(out.html + out.error, RAW_CODES);
  }

  // Reported-cost usage of an uncataloged source selected via the qualified key is simulated from its reported cost.
  assert.equal(F.reported_qualified.ok, true);
  let out = await run(SELECTED.unpriced, 'all', F.reported_qualified);
  assert.equal(out.error, '');
  assert.match(out.html, /Estimated savings/);
  assert.doesNotMatch(out.html, /no catalog rate|No matching usage/);

  // Priced source with an unrelated unpriced model: totals render and the exclusion is disclosed.
  out = await run(SELECTED.opus, 'all', F.priced_with_unrelated_unpriced);
  assert.match(out.html, /Estimated savings/);
  assert.match(out.html, /Excluded/);
  assert.match(out.html, /gemini-default/);
  assert.doesNotMatch(out.html, /no catalog rate/);

  // Priced source whose role has no usage while unrelated unpriced usage exists: plain no-match + exclusion notice.
  assert.deepEqual(F.priced_role_no_match_with_unrelated_unpriced.reasons, ['unknown_price', 'no_matching_usage']);
  out = await run(SELECTED.opus, 'subagent', F.priced_role_no_match_with_unrelated_unpriced);
  assert.match(out.html, /No matching usage for Claude Opus 4\.6 \(Subagent\)/);
  assert.match(out.html, /Untouched priced spend remains \$\d/);
  assert.match(out.html, /Excluded/);
  assert.doesNotMatch(out.html, /no catalog rate|Estimated savings/);
  assert.doesNotMatch(out.html + out.error, RAW_CODES);

  // Genuine no role match, complete pricing: original message and untouched spend.
  assert.equal(F.priced_genuine_no_match.status, 'no_matching_usage');
  out = await run(SELECTED.opus, 'subagent', F.priced_genuine_no_match);
  assert.match(out.html, /No matching usage for Claude Opus 4\.6 \(Subagent\)/);
  assert.match(out.html, /Untouched view spend remains \$\d/);
  assert.doesNotMatch(out.html, /no catalog|Excluded/i);

  // Changing the choice resets the stale message.
  h.elements['routing-sim-source'].value = SELECTED.unpriced;
  h.elements['routing-sim-source'].fire('change');
  assert.equal(h.elements['routing-sim-results'].hidden, true);

  // Filter change resets results, then observed sources with no priced destinations explain why.
  h.radios[1].fire('click');
  h.usageCalls()[1].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  assert.equal(h.elements['routing-sim-results'].hidden, true);
  h.simCalls()[h.simCalls().length - 1].resolveJson({
    source_models: F.options.source_models,
    destination_models: [],
  });
  await h.flushMicrotasks();
  assert.equal(h.elements['routing-sim-status'].hidden, false);
  assert.match(h.elements['routing-sim-status'].textContent, /observed models/i);
  assert.match(h.elements['routing-sim-status'].textContent, /no priced destination/i);
  assert.doesNotMatch(h.elements['routing-sim-status'].textContent, /No model usage recorded/);
  assert.equal(h.elements['routing-sim-calculate'].disabled, true);
}

async function scenarioTaskCostAndBenchmarkStates() {
  const h = createHarness();
  await h.start();

  // Lazy guard: startup and Insights tab open without expanding simulator must not fetch.
  assert.equal(h.simCalls().length, 0);
  h.usageCalls()[0].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  h.openTab(2);
  await h.flushMicrotasks();
  assert.equal(h.simCalls().length, 0);

  // Expand simulator -> unconfigured options show optional instructions, no key form.
  h.elements['routing-sim-toggle'].fire('click');
  assert.equal(h.simCalls().length, 1);
  h.simCalls()[0].resolveJson(makeOptionsPayload({
    benchmark: { status: 'unconfigured', version: null, fetched_at: null },
  }));
  await h.flushMicrotasks();

  const unconfNote = h.elements['routing-sim-benchmark-note'];
  assert.equal(unconfNote.hidden, false);
  assert.match(unconfNote.innerHTML, /https:\/\/artificialanalysis\.ai\/api-key-management-redirect/);
  assert.match(unconfNote.innerHTML, /python scripts\/configure_artificial_analysis\.py/);
  assert.doesNotMatch(unconfNote.innerHTML, /<input/i);

  // Close and reopen after setting key (unchanged scope): must refresh options when previously unconfigured or invalid_key.
  h.elements['routing-sim-toggle'].fire('click');
  assert.equal(h.elements['routing-sim-panel'].hidden, true);
  h.elements['routing-sim-toggle'].fire('click');
  assert.equal(h.elements['routing-sim-panel'].hidden, false);
  assert.equal(h.simCalls().length, 2);
  h.simCalls()[1].resolveJson(makeOptionsPayload({
    benchmark: { status: 'invalid_key', version: null, fetched_at: null },
  }));
  await h.flushMicrotasks();
  assert.match(h.elements['routing-sim-benchmark-note'].innerHTML, /Key invalid/);

  // Close and reopen again from invalid_key -> refreshes options and picks up fresh key.
  h.elements['routing-sim-toggle'].fire('click');
  h.elements['routing-sim-toggle'].fire('click');
  assert.equal(h.simCalls().length, 3);
  h.simCalls()[2].resolveJson(makeOptionsPayload({
    benchmark: { status: 'fresh', version: 'v2', fetched_at: 1765000000 },
  }));
  await h.flushMicrotasks();
  assert.equal(h.elements['routing-sim-benchmark-note'].hidden, true);

  // Closing and reopening when already fresh with unchanged scope must NOT re-fetch options.
  h.elements['routing-sim-toggle'].fire('click');
  h.elements['routing-sim-toggle'].fire('click');
  assert.equal(h.simCalls().length, 3);

  // Task cost mode with stale benchmark + untrusted model name escaping + effort + realistic non-null source cache_hit_rate.
  h.elements['routing-sim-source'].value = 'claude|Claude Opus 4.6';
  h.elements['routing-sim-destination'].value = 'claude|Claude Sonnet 4.6';
  h.elements['routing-sim-form'].fire('submit');
  assert.equal(h.simCalls().length, 4);
  h.simCalls()[3].resolveJson({
    ok: true,
    status: 'ok',
    reasons: [],
    role: 'all',
    source: { canonical_model: 'Claude Opus 4.6' },
    destination: { canonical_model: 'Claude Sonnet 4.6' },
    is_identity: false,
    baseline_cost_usd: 12.0,
    simulated_cost_usd: 4.0,
    cost_delta_usd: -8.0,
    savings_usd: 8.0,
    savings_pct: 66.67,
    routed: {
      session_count: 2,
      call_count: 10,
      total_tokens: 500000,
      cache_hit_rate: 42.5,
      baseline_cost_usd: 12.0,
      simulated_cost_usd: 4.0,
      savings_usd: 8.0,
      savings_pct: 66.67,
    },
    untouched: { session_count: 0, call_count: 0, total_tokens: 0, cost_usd: 0.0 },
    excluded: { session_count: 0, call_count: 0, total_tokens: 0, by_reason: {}, models: [] },
    cost_complete: true,
    benchmark: { status: 'stale', version: 'v2', fetched_at: 1765000000 },
    estimate: {
      method: 'task',
      reason: null,
      source_name: 'GPT Astra <script>6 (Medium)',
      destination_name: 'Sonnet 4.6 (High)',
      source_cost_per_task: 0.06,
      destination_cost_per_task: 0.02,
      estimated_tasks: 200,
    },
  });
  await h.flushMicrotasks();

  const taskHtml = h.elements['routing-sim-results'].innerHTML;
  assert.match(taskHtml, /Task cost/);
  assert.match(taskHtml, /Stale/);
  assert.match(taskHtml, /GPT Astra &lt;script&gt;6 \(Medium\) \(\$0\.060\/task\) → Sonnet 4\.6 \(High\) \(\$0\.020\/task\)/);
  assert.match(taskHtml, /API cost \$12\.00 × \(\$0\.020 \/ \$0\.060\) ≈ \$4\.00/);
  assert.match(taskHtml, /~200 benchmark-equivalent tasks/);
  assert.match(taskHtml, /at source API rates/);
  assert.match(taskHtml, /Routed \$4\.00 at Sonnet 4\.6 \(High\) cost per task/);
  assert.match(taskHtml, /href="https:\/\/artificialanalysis\.ai\/"/);
  assert.doesNotMatch(taskHtml, /<script>6/);
  assert.doesNotMatch(taskHtml, /at Claude Sonnet 4\.6 rates/);
  assert.doesNotMatch(taskHtml, /42\.5%|Tokens \(Cache hit\)|cache preserv/i);
  assert.equal(h.elements['routing-sim-benchmark-note'].hidden, true);

  // Tiny positive CPTs must never render $0.0000.
  h.elements['routing-sim-form'].fire('submit');
  assert.equal(h.simCalls().length, 5);
  h.simCalls()[4].resolveJson({
    ok: true,
    status: 'ok',
    reasons: [],
    role: 'all',
    source: { canonical_model: 'Claude Opus 4.6' },
    destination: { canonical_model: 'Claude Sonnet 4.6' },
    is_identity: false,
    baseline_cost_usd: 0.0016,
    simulated_cost_usd: 0.0002,
    cost_delta_usd: -0.0014,
    savings_usd: 0.0014,
    savings_pct: 87.5,
    routed: {
      session_count: 1,
      call_count: 1,
      total_tokens: 1200,
      cache_hit_rate: 15.0,
      baseline_cost_usd: 0.0016,
      simulated_cost_usd: 0.0002,
      savings_usd: 0.0014,
      savings_pct: 87.5,
    },
    untouched: { session_count: 0, call_count: 0, total_tokens: 0, cost_usd: 0.0 },
    excluded: { session_count: 0, call_count: 0, total_tokens: 0, by_reason: {}, models: [] },
    cost_complete: true,
    benchmark: { status: 'fresh', version: 'v2', fetched_at: 1765000000 },
    estimate: {
      method: 'task',
      reason: null,
      source_name: 'Tiny Source (Low)',
      destination_name: 'Tiny Dest (Minimal)',
      source_cost_per_task: 0.00004,
      destination_cost_per_task: 0.000005,
      estimated_tasks: 40,
    },
  });
  await h.flushMicrotasks();

  const tinyCptHtml = h.elements['routing-sim-results'].innerHTML;
  assert.match(tinyCptHtml, /\$0\.000040/);
  assert.match(tinyCptHtml, /\$0\.0000050/);
  assert.doesNotMatch(tinyCptHtml, /\$0\.0000(?![0-9])/);
  assert.doesNotMatch(tinyCptHtml, /15\.0%/);

  // Tiny nonzero tasks must never render ~0.
  h.elements['routing-sim-form'].fire('submit');
  assert.equal(h.simCalls().length, 6);
  h.simCalls()[5].resolveJson({
    ok: true,
    status: 'ok',
    reasons: [],
    role: 'all',
    source: { canonical_model: 'Claude Opus 4.6' },
    destination: { canonical_model: 'Claude Sonnet 4.6' },
    is_identity: false,
    baseline_cost_usd: 0.0008,
    simulated_cost_usd: 0.0002,
    cost_delta_usd: -0.0006,
    savings_usd: 0.0006,
    savings_pct: 75.0,
    routed: {
      session_count: 1,
      call_count: 1,
      total_tokens: 400,
      cache_hit_rate: 10.0,
      baseline_cost_usd: 0.0008,
      simulated_cost_usd: 0.0002,
      savings_usd: 0.0006,
      savings_pct: 75.0,
    },
    untouched: { session_count: 0, call_count: 0, total_tokens: 0, cost_usd: 0.0 },
    excluded: { session_count: 0, call_count: 0, total_tokens: 0, by_reason: {}, models: [] },
    cost_complete: true,
    benchmark: { status: 'fresh', version: 'v2', fetched_at: 1765000000 },
    estimate: {
      method: 'task',
      reason: null,
      source_name: 'Claude Opus 4.6 (High)',
      destination_name: 'Claude Sonnet 4.6 (High)',
      source_cost_per_task: 0.2,
      destination_cost_per_task: 0.05,
      estimated_tasks: 0.004,
    },
  });
  await h.flushMicrotasks();

  const tinyTaskHtml = h.elements['routing-sim-results'].innerHTML;
  assert.match(tinyTaskHtml, /~0\.004 benchmark-equivalent tasks/);
  assert.doesNotMatch(tinyTaskHtml, /~0 benchmark-equivalent tasks/);

  // Tokens fallback mode with invalid_key + no_data avoids duplicate key-rejected notice.
  h.elements['routing-sim-form'].fire('submit');
  assert.equal(h.simCalls().length, 7);
  h.simCalls()[6].resolveJson({
    ok: true,
    status: 'ok',
    reasons: [],
    role: 'all',
    source: { canonical_model: 'Claude Opus 4.6' },
    destination: { canonical_model: 'Claude Sonnet 4.6' },
    is_identity: false,
    baseline_cost_usd: 12.0,
    simulated_cost_usd: 6.0,
    cost_delta_usd: -6.0,
    savings_usd: 6.0,
    savings_pct: 50.0,
    routed: {
      session_count: 2,
      call_count: 10,
      total_tokens: 500000,
      cache_hit_rate: 20.0,
      baseline_cost_usd: 12.0,
      simulated_cost_usd: 6.0,
      savings_usd: 6.0,
      savings_pct: 50.0,
    },
    untouched: { session_count: 0, call_count: 0, total_tokens: 0, cost_usd: 0.0 },
    excluded: { session_count: 0, call_count: 0, total_tokens: 0, by_reason: {}, models: [] },
    cost_complete: true,
    benchmark: { status: 'invalid_key', version: null, fetched_at: null },
    estimate: {
      method: 'tokens',
      reason: 'no_data',
      source_name: null,
      destination_name: null,
      source_cost_per_task: null,
      destination_cost_per_task: null,
      estimated_tasks: null,
    },
  });
  await h.flushMicrotasks();
  const noDataFallbackHtml = h.elements['routing-sim-results'].innerHTML;
  assert.match(noDataFallbackHtml, /Same-token fallback/);
  assert.match(noDataFallbackHtml, /Repriced same token counts using catalog rates/);
  assert.doesNotMatch(noDataFallbackHtml, /API key was rejected/);
  assert.equal(h.elements['routing-sim-benchmark-note'].hidden, false);
  assert.match(h.elements['routing-sim-benchmark-note'].innerHTML, /Key invalid/);

  // Tokens fallback mode with invalid_key + unmatched -> shows fallback reason, no attribution, invalid_key note.
  h.elements['routing-sim-form'].fire('submit');
  assert.equal(h.simCalls().length, 8);
  h.simCalls()[7].resolveJson({
    ok: true,
    status: 'ok',
    reasons: [],
    role: 'all',
    source: { canonical_model: 'Claude Opus 4.6' },
    destination: { canonical_model: 'Claude Sonnet 4.6' },
    is_identity: false,
    baseline_cost_usd: 12.0,
    simulated_cost_usd: 6.0,
    cost_delta_usd: -6.0,
    savings_usd: 6.0,
    savings_pct: 50.0,
    routed: {
      session_count: 2,
      call_count: 10,
      total_tokens: 500000,
      cache_hit_rate: 20.0,
      baseline_cost_usd: 12.0,
      simulated_cost_usd: 6.0,
      savings_usd: 6.0,
      savings_pct: 50.0,
    },
    untouched: { session_count: 0, call_count: 0, total_tokens: 0, cost_usd: 0.0 },
    excluded: { session_count: 0, call_count: 0, total_tokens: 0, by_reason: {}, models: [] },
    cost_complete: true,
    benchmark: { status: 'invalid_key', version: null, fetched_at: null },
    estimate: {
      method: 'tokens',
      reason: 'unmatched',
      source_name: null,
      destination_name: null,
      source_cost_per_task: null,
      destination_cost_per_task: null,
      estimated_tasks: null,
    },
  });
  await h.flushMicrotasks();

  const fallbackHtml = h.elements['routing-sim-results'].innerHTML;
  assert.match(fallbackHtml, /Same-token fallback/);
  assert.match(fallbackHtml, /A unique benchmark for the required effort is unavailable for one or both models/);
  assert.doesNotMatch(fallbackHtml, /href="https:\/\/artificialanalysis\.ai\/"/);
  assert.equal(h.elements['routing-sim-benchmark-note'].hidden, false);
  assert.match(h.elements['routing-sim-benchmark-note'].innerHTML, /Key invalid/);
  assert.match(h.elements['routing-sim-benchmark-note'].innerHTML, /python scripts\/configure_artificial_analysis\.py/);

  // Identity estimate mode.
  h.elements['routing-sim-form'].fire('submit');
  assert.equal(h.simCalls().length, 9);
  h.simCalls()[8].resolveJson({
    ok: true,
    status: 'ok',
    reasons: [],
    role: 'all',
    source: { canonical_model: 'Claude Opus 4.6' },
    destination: { canonical_model: 'Claude Opus 4.6' },
    is_identity: true,
    baseline_cost_usd: 12.0,
    simulated_cost_usd: 12.0,
    cost_delta_usd: 0.0,
    savings_usd: 0.0,
    savings_pct: 0.0,
    routed: {
      session_count: 2,
      call_count: 10,
      total_tokens: 500000,
      cache_hit_rate: 20.0,
      baseline_cost_usd: 12.0,
      simulated_cost_usd: 12.0,
      savings_usd: 0.0,
      savings_pct: 0.0,
    },
    untouched: { session_count: 0, call_count: 0, total_tokens: 0, cost_usd: 0.0 },
    excluded: { session_count: 0, call_count: 0, total_tokens: 0, by_reason: {}, models: [] },
    cost_complete: true,
    benchmark: { status: 'fresh', version: 'v2', fetched_at: 1765000000 },
    estimate: {
      method: 'identity',
      reason: null,
      source_name: null,
      destination_name: null,
      source_cost_per_task: null,
      destination_cost_per_task: null,
      estimated_tasks: null,
    },
  });
  await h.flushMicrotasks();
  assert.match(h.elements['routing-sim-results'].innerHTML, /Identity/);
  assert.equal(h.elements['routing-sim-benchmark-note'].hidden, true);
}

async function scenarioLoaderDeferredHandoffAndRetry() {
  // 1. Deferred loading, latest scope capture, deduplicated injection, failure/retry, single first-click fetch, no double toggle handlers.
  const h = createHarness({ useLoader: true });
  await h.start();

  assert.equal(h.injectedScripts.length, 0);
  assert.equal(h.simCalls().length, 0);
  h.usageCalls()[0].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  assert.equal(h.injectedScripts.length, 0);
  assert.equal(h.simCalls().length, 0);

  // Switch filter to codex + 7d BEFORE opening simulator -> loader captures latest scope without injecting script.
  h.radios[1].fire('click');
  h.usageCalls()[1].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  h.elements['time-range-select'].value = '7d';
  h.elements['time-range-select'].fire('change', { target: h.elements['time-range-select'] });
  h.usageCalls()[2].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  h.openTab(2);
  await h.flushMicrotasks();
  assert.equal(h.injectedScripts.length, 0);
  assert.equal(h.simCalls().length, 0);

  // First click injects simulator script once; repeated setExpanded(true) while loading deduplicates injection.
  h.elements['routing-sim-toggle'].fire('click');
  assert.equal(h.injectedScripts.length, 1);
  h.window.DashboardRoutingSimulator.setExpanded(true);
  assert.equal(h.injectedScripts.length, 1);
  assert.equal(h.simCalls().length, 0);

  // Script load failure shows retry button and allows retry.
  h.failInjectedScript(h.injectedScripts[0]);
  await h.flushMicrotasks();
  assert.equal(h.elements['routing-sim-error'].hidden, false);
  assert.match(h.elements['routing-sim-error'].innerHTML, /data-action="retry-loader"/);
  assert.equal(h.simCalls().length, 0);

  // Click Retry -> injects a new script tag, hands off latest scope + insightsOpen, invokes setExpanded(true) -> single fetch.
  const retryBtn = makeElement('retry-loader', 'button', { dataset: { action: 'retry-loader' } });
  h.elements['routing-sim-error'].fire('click', { target: retryBtn });
  assert.equal(h.injectedScripts.length, 2);
  h.loadInjectedScript(h.injectedScripts[1]);
  await h.flushMicrotasks();

  assert.equal(h.elements['routing-sim-panel'].hidden, false);
  assert.equal(h.elements['routing-sim-toggle'].getAttribute('aria-expanded'), 'true');
  assert.equal(h.simCalls().length, 1);
  assert.equal(h.simCalls()[0].url, '/api/routing-simulation?tool=codex&time_range=7d');

  h.simCalls()[0].resolveJson(makeOptionsPayload());
  await h.flushMicrotasks();
  assert.equal(h.elements['routing-sim-source'].disabled, false);

  // Subsequent toggle clicks must collapse and reopen cleanly with no double toggle handlers or duplicate fetches.
  h.elements['routing-sim-toggle'].fire('click');
  assert.equal(h.elements['routing-sim-panel'].hidden, true);
  assert.equal(h.elements['routing-sim-toggle'].getAttribute('aria-expanded'), 'false');
  h.elements['routing-sim-toggle'].fire('click');
  assert.equal(h.elements['routing-sim-panel'].hidden, false);
  assert.equal(h.elements['routing-sim-toggle'].getAttribute('aria-expanded'), 'true');
  assert.equal(h.simCalls().length, 1);

  // 2. Cancelling expansion via second click while script is loading prevents setExpanded(true) and API fetch.
  const h2 = createHarness({ useLoader: true });
  await h2.start();
  h2.usageCalls()[0].resolveJson(makeUsagePayload());
  await h2.flushMicrotasks();
  h2.openTab(2);
  await h2.flushMicrotasks();
  h2.elements['routing-sim-toggle'].fire('click');
  assert.equal(h2.injectedScripts.length, 1);
  h2.elements['routing-sim-toggle'].fire('click');
  assert.equal(h2.elements['routing-sim-panel'].hidden, true);
  h2.loadInjectedScript(h2.injectedScripts[0]);
  await h2.flushMicrotasks();
  assert.equal(h2.elements['routing-sim-panel'].hidden, true);
  assert.equal(h2.simCalls().length, 0);

  // 3. Cancellation via abortPending() while script is loading prevents stale scope fetch until new scope arrives.
  const h3 = createHarness({ useLoader: true });
  await h3.start();
  h3.usageCalls()[0].resolveJson(makeUsagePayload());
  await h3.flushMicrotasks();
  h3.openTab(2);
  await h3.flushMicrotasks();
  h3.elements['routing-sim-toggle'].fire('click');
  assert.equal(h3.injectedScripts.length, 1);
  h3.window.DashboardRoutingSimulator.abortPending();
  h3.loadInjectedScript(h3.injectedScripts[0]);
  await h3.flushMicrotasks();
  assert.equal(h3.simCalls().length, 0);
  h3.window.DashboardRoutingSimulator.setScope({ tool: 'codex', timeRange: 'month', start: '', end: '' });
  await h3.flushMicrotasks();
  assert.equal(h3.simCalls().length, 1);
  assert.equal(h3.simCalls()[0].url, '/api/routing-simulation?tool=codex&time_range=month');
}

async function scenarioSameScopePreservesSimulation() {
  const h = createHarness();
  const scope = { tool: 'all', timeRange: 'month', start: '', end: '' };
  await h.start();
  h.usageCalls()[0].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  h.openTab(2);
  h.elements['routing-sim-toggle'].fire('click');
  h.simCalls()[0].resolveJson(makeOptionsPayload({ benchmark: { status: 'unconfigured', version: null, fetched_at: null } }));
  await h.flushMicrotasks();
  h.elements['routing-sim-source'].value = 'claude|Claude Opus 4.6';
  h.elements['routing-sim-role'].value = 'driver';
  h.elements['routing-sim-destination'].value = 'claude|Claude Sonnet 4.6';
  h.elements['routing-sim-form'].fire('submit');
  h.window.DashboardRoutingSimulator.setScope(scope);
  assert.equal(h.simCalls().length, 2);
  h.simCalls()[1].resolveJson({
    ok: true, status: 'ok', role: 'driver', reasons: [],
    source: { canonical_model: 'Claude Opus 4.6' },
    destination: { canonical_model: 'Claude Sonnet 4.6' },
    estimate: { method: 'tokens', reason: 'no_data' },
    benchmark: { status: 'unconfigured', version: null, fetched_at: null },
    routed: {}, untouched: {}, excluded: {},
  });
  await h.flushMicrotasks();
  assert.equal(h.elements['routing-sim-results'].hidden, false);
  const resultHtml = h.elements['routing-sim-results'].innerHTML;
  h.window.DashboardRoutingSimulator.setScope(scope);
  await h.flushMicrotasks();
  assert.equal(h.simCalls().length, 2);
  assert.equal(h.elements['routing-sim-results'].hidden, false);
  assert.equal(h.elements['routing-sim-results'].innerHTML, resultHtml);
  assert.equal(h.elements['routing-sim-source'].value, 'claude|Claude Opus 4.6');
  assert.equal(h.elements['routing-sim-role'].value, 'driver');
  assert.equal(h.elements['routing-sim-destination'].value, 'claude|Claude Sonnet 4.6');
}

async function scenarioTodayOptionsRefreshAfterNewUsage() {
  const h = createHarness({ useLoader: true, restoredCapability: true });
  await h.start();
  h.usageCalls()[0].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  h.elements['time-range-select'].value = 'today';
  h.elements['time-range-select'].fire('change');
  const empty = makeUsagePayload();
  empty.summary = { ...empty.summary, total_tokens: 0, call_count: 0, session_count: 0, cost_cached_usd: 0 };
  empty.models = [];
  empty.timeline = [{ date: '2026-12-05', total_tokens: 0, call_count: 0, cost_cached_usd: 0 }];
  h.usageCalls()[1].resolveJson(empty);
  await h.flushMicrotasks();
  h.openTab(2);
  h.elements['routing-sim-toggle'].fire('click');
  h.loadInjectedScript(h.injectedScripts[0]);
  await h.flushMicrotasks();
  assert.match(h.simCalls()[0].url, /time_range=today.*capability=true/);
  h.simCalls()[0].resolveJson(makeOptionsPayload({ source_models: [], benchmark: { status: 'fresh' } }));
  await h.flushMicrotasks();
  assert.equal(h.elements['routing-sim-status'].textContent, 'No model usage recorded in this filter.');

  h.elements['refresh-btn'].fire('click');
  h.usageCalls()[2].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  assert.equal(h.simCalls().length, 2, 'new usage should refresh simulator options');
  assert.match(h.simCalls()[1].url, /time_range=today.*capability=true/);
  h.simCalls()[1].resolveJson(makeOptionsPayload({ benchmark: { status: 'fresh' } }));
  await h.flushMicrotasks();
  assert.ok(h.elements['routing-sim-source'].options.some((option) => option.value === 'claude|Claude Opus 4.6'));
  assert.notEqual(h.elements['routing-sim-status'].textContent, 'No model usage recorded in this filter.');
}

async function scenarioTodaySimulationRefreshOnNewDay() {
  const h = createHarness();
  await h.start();
  h.usageCalls()[0].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  h.elements['time-range-select'].value = 'today';
  h.elements['time-range-select'].fire('change');
  h.usageCalls()[1].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  h.openTab(2);
  h.elements['routing-sim-toggle'].fire('click');
  h.simCalls()[0].resolveJson(makeOptionsPayload({ benchmark: { status: 'fresh' } }));
  await h.flushMicrotasks();
  h.elements['routing-sim-source'].value = 'claude|Claude Opus 4.6';
  h.elements['routing-sim-role'].value = 'driver';
  h.elements['routing-sim-destination'].value = 'claude|Claude Sonnet 4.6';
  h.elements['routing-sim-form'].fire('submit');
  h.simCalls()[1].resolveJson({
    ok: true, status: 'ok', role: 'driver', reasons: [],
    source: { canonical_model: 'Claude Opus 4.6' },
    destination: { canonical_model: 'Claude Sonnet 4.6' },
    estimate: { method: 'tokens', reason: 'no_data' }, benchmark: { status: 'fresh' },
    routed: {}, untouched: {}, excluded: {},
  });
  await h.flushMicrotasks();
  assert.equal(h.elements['routing-sim-results'].hidden, false);
  const resultHtml = h.elements['routing-sim-results'].innerHTML;
  h.elements['refresh-btn'].fire('click');
  h.usageCalls()[2].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  assert.equal(h.simCalls().length, 2, 'unchanged usage should preserve the result');
  assert.equal(h.elements['routing-sim-results'].innerHTML, resultHtml);
  assert.equal(h.elements['routing-sim-results'].hidden, false);

  h.elements['refresh-btn'].fire('click');
  const nextDay = makeUsagePayload();
  nextDay.timeline[0].date = '2026-12-06';
  h.usageCalls()[3].resolveJson(nextDay);
  await h.flushMicrotasks();
  assert.equal(h.simCalls().length, 3, 'new local day should refresh simulator options');
  assert.match(h.simCalls()[2].url, /time_range=today/);
  assert.equal(h.elements['routing-sim-results'].hidden, true);
  h.simCalls()[2].resolveJson(makeOptionsPayload({ benchmark: { status: 'fresh' } }));
  await h.flushMicrotasks();
}

async function scenarioReopenUsesLatestBenchmarkStatus() {
  const h = createHarness();
  await h.start();
  h.usageCalls()[0].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  h.openTab(2);
  h.elements['routing-sim-toggle'].fire('click');
  h.simCalls()[0].resolveJson(makeOptionsPayload({ benchmark: { status: 'unavailable', version: null, fetched_at: null } }));
  await h.flushMicrotasks();
  h.elements['routing-sim-source'].value = 'claude|Claude Opus 4.6';
  h.elements['routing-sim-destination'].value = 'claude|Claude Sonnet 4.6';
  h.elements['routing-sim-form'].fire('submit');
  h.simCalls()[1].resolveJson({
    ok: true, status: 'ok', role: 'all', reasons: [],
    source: { canonical_model: 'Claude Opus 4.6' },
    destination: { canonical_model: 'Claude Sonnet 4.6' },
    estimate: { method: 'tokens', reason: 'no_data' },
    benchmark: { status: 'invalid_key', version: null, fetched_at: null },
    routed: {}, untouched: {}, excluded: {},
  });
  await h.flushMicrotasks();
  assert.match(h.elements['routing-sim-benchmark-note'].innerHTML, /Key invalid/);
  h.elements['routing-sim-toggle'].fire('click');
  h.elements['routing-sim-toggle'].fire('click');
  assert.equal(h.simCalls().length, 3);
}

async function scenarioLoaderRestoresScopeAfterFailedRefresh() {
  const h = createHarness({ useLoader: true });
  await h.start();
  h.usageCalls()[0].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  h.elements['refresh-btn'].fire('click');
  h.usageCalls()[1].resolveHttpError(500);
  await h.flushMicrotasks();
  h.openTab(2);
  h.elements['routing-sim-toggle'].fire('click');
  h.loadInjectedScript(h.injectedScripts[0]);
  await h.flushMicrotasks();
  assert.equal(h.simCalls().length, 1);
  assert.equal(h.simCalls()[0].url, '/api/routing-simulation?tool=all&time_range=month');
}

async function scenarioCapabilityAssessment() {
  const h = createHarness();
  await h.start();
  h.usageCalls()[0].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  h.openTab(2);
  h.elements['routing-sim-toggle'].fire('click');
  h.simCalls()[0].resolveJson(makeOptionsPayload());
  await h.flushMicrotasks();
  const source = h.elements['routing-sim-source'];
  const destination = h.elements['routing-sim-destination'];
  source.value = 'claude|Claude Opus 4.6';
  destination.value = 'claude|Claude Sonnet 4.6';
  h.elements['routing-sim-capability'].checked = true;
  h.elements['routing-sim-capability'].fire('change');
  assert.match(h.simCalls()[1].url, /capability=true/);
  const options = makeOptionsPayload();
  options.benchmark = {status: 'unconfigured'};
  options.source_models.forEach((m) => { m.default_effort = 'high'; m.available_efforts = ['high', 'max']; });
  options.destination_models.forEach((m) => { m.default_effort = 'high'; m.available_efforts = ['max']; });
  h.simCalls()[1].resolveJson(options);
  await h.flushMicrotasks();
  assert.equal(h.elements['routing-sim-benchmark-note'].hidden, true);
  assert.equal(source.value, 'claude|Claude Opus 4.6');
  assert.equal(h.elements['routing-sim-destination-effort'].value, 'high');
  assert.match(h.elements['routing-sim-destination-effort'].options[0].textContent, /unavailable/);
  assert.ok(h.elements['routing-sim-destination-effort'].options.every((option) => option.value));
  h.elements['routing-sim-form'].fire('submit');
  const query = new URL(h.simCalls()[2].url, 'http://localhost').searchParams;
  assert.equal(query.get('capability'), 'true');
  assert.equal(query.get('source_effort'), 'high');
  assert.equal(query.get('destination_effort'), 'high');
  assert.equal(query.get('frontiercode_weight'), '60');
  h.simCalls()[2].resolveJson({ok: true, is_identity: true, benchmark: {status: 'invalid_key'}, assessment: {
    status: 'trade_off', baseline_cost_usd: 100, estimated_cost_usd: 25,
    estimated_cost_change: 0.000001, credited_savings_usd: 30, coding_gap: 0,
    intelligence_credit: 1, coding_credit: 0.4, final_credit: 0.4,
    limiting_factor: 'coding', caveats: ['terminalbench_warning'],
    inputs: {source_effort: 'high', destination_effort: 'high', frontiercode_weight: 100},
    provenance: {source: 'synthetic', date: '2026-01-01', versions: {intelligence:'5.0.2',frontiercode:'2.0',terminalbench:'4.1'}},
    coverage: {partial: true, excluded: true},
  }, excluded: {}});
  await h.flushMicrotasks();
  const html = h.elements['routing-sim-results'].innerHTML;
  assert.match(html, /trade off/);
  assert.match(html, /Credited routed savings/);
  assert.match(html, /40\.0%/);
  assert.match(html, /\+\$0\.000001/);
  assert.equal(h.elements['routing-sim-benchmark-note'].hidden, true);
  assert.match(html, /Partial routed coverage/);
  assert.doesNotMatch(html, /Same model selected/);
  h.elements['routing-sim-weight'].value = '100';
  h.elements['routing-sim-weight'].fire('input');
  assert.equal(h.elements['routing-sim-results'].hidden, true);
  assert.equal(h.simCalls().length, 3);
  assert.equal(h.elements['routing-sim-weight-value'].textContent, '100%');
  h.elements['routing-sim-weight'].value = '90';
  h.elements['routing-sim-weight'].fire('input');
  assert.equal(h.simCalls().length, 3);
  h.elements['routing-sim-weight'].value = '100';
  h.elements['routing-sim-weight'].fire('change');
  assert.match(h.simCalls()[3].url, /frontiercode_weight=100/);
  h.elements['routing-sim-weight'].value = '50';
  h.elements['routing-sim-weight'].fire('input');
  assert.equal(h.simCalls()[3].aborted, true);
  assert.equal(h.simCalls().length, 4);
  h.elements['routing-sim-weight'].fire('change');
  h.simCalls()[4].resolveJson({ok: true, simulated_cost_usd: 42, assessment: {status:'unassessed', reason:'snapshot_unavailable'}, excluded:{}});
  await h.flushMicrotasks();
  assert.match(h.elements['routing-sim-results'].innerHTML, /Legacy fallback cost/);
  assert.doesNotMatch(h.elements['routing-sim-results'].innerHTML, /comparison-positive/);
}

async function scenarioCapabilityOptions() {
  const h = createHarness({restoredCapability: true});
  await h.start();
  assert.equal(h.elements['routing-sim-capability-controls'].hidden, false);
  assert.equal(h.elements['routing-sim-capability-assumptions'].hidden, false);
  assert.equal(h.elements['routing-sim-cost-assumptions'].hidden, true);
  h.usageCalls()[0].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  h.openTab(2);
  h.elements['routing-sim-toggle'].fire('click');
  const options = makeOptionsPayload();
  assert.match(h.simCalls()[0].url, /capability=true/);
  options.source_models.forEach((m) => { m.default_effort = 'high'; m.available_efforts = ['high', 'max']; });
  options.destination_models.forEach((m) => { m.default_effort = 'high'; m.available_efforts = ['high', 'max']; });
  options.capability_reason = 'snapshot_invalid';
  h.simCalls()[0].resolveJson(options);
  await h.flushMicrotasks();
  const reason = h.elements['routing-sim-capability-reason'];
  assert.match(reason.textContent, /bundled.*invalid/i);

  const source = h.elements['routing-sim-source'];
  const destination = h.elements['routing-sim-destination'];
  source.value = 'claude|Claude Opus 4.6';
  source.fire('change');
  destination.value = 'claude|Claude Sonnet 4.6';
  destination.fire('change');
  h.elements['routing-sim-source-effort'].value = 'max';
  h.elements['routing-sim-destination-effort'].value = 'max';
  h.window.DashboardRoutingSimulator.setScope({tool:'claude-code',timeRange:'month'});
  options.capability_reason = 'snapshot_ambiguous';
  h.simCalls()[1].resolveJson(options);
  await h.flushMicrotasks();
  assert.match(reason.textContent, /duplicate/i);
  assert.equal(source.value, 'claude|Claude Opus 4.6');
  assert.equal(h.elements['routing-sim-source-effort'].value, 'max');
  assert.equal(h.elements['routing-sim-destination-effort'].value, 'max');
  source.value = 'claude|Claude Sonnet 4.6';
  source.fire('change');
  assert.equal(h.elements['routing-sim-source-effort'].value, 'high');
  options.capability_reason = 'version_mismatch';
  h.window.DashboardRoutingSimulator.loadOptions();
  h.simCalls()[2].resolveJson(options);
  await h.flushMicrotasks();
  assert.match(reason.textContent, /version/i);
  options.capability_reason = 'snapshot_unavailable';
  h.window.DashboardRoutingSimulator.loadOptions();
  h.simCalls()[3].resolveJson(options);
  await h.flushMicrotasks();
  assert.match(reason.textContent, /bundled.*(?:missing|unavailable)/i);
  options.capability_reason = null;
  h.window.DashboardRoutingSimulator.loadOptions();
  h.simCalls()[4].resolveJson(options);
  await h.flushMicrotasks();
  assert.equal(reason.hidden, true);
  h.elements['routing-sim-capability'].checked = false;
  h.elements['routing-sim-capability'].fire('change');
  assert.doesNotMatch(h.simCalls()[5].url, /capability=true/);
  assert.equal(h.elements['routing-sim-capability-controls'].hidden, true);
  assert.equal(h.elements['routing-sim-capability-assumptions'].hidden, true);
  assert.equal(h.elements['routing-sim-cost-assumptions'].hidden, false);
  h.elements['routing-sim-capability'].checked = true;
  h.elements['routing-sim-capability'].fire('change');
  assert.match(h.simCalls()[6].url, /capability=true/);
  assert.equal(h.elements['routing-sim-capability-controls'].hidden, false);
  assert.equal(h.elements['routing-sim-capability-assumptions'].hidden, false);
  assert.equal(h.elements['routing-sim-cost-assumptions'].hidden, true);
}

function makeCapabilityOptions() {
  const options = makeOptionsPayload();
  options.source_models.forEach((m) => { m.default_effort = 'medium'; m.available_efforts = ['medium', 'high', 'xhigh']; });
  options.destination_models.forEach((m) => { m.default_effort = 'high'; m.available_efforts = ['high', 'max']; });
  return options;
}

async function scenarioCapabilityEffortsSurviveModeToggle() {
  const h = createHarness({restoredCapability: true});
  await h.start();
  h.usageCalls()[0].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  h.openTab(2);
  h.elements['routing-sim-toggle'].fire('click');
  h.simCalls()[0].resolveJson(makeCapabilityOptions());
  await h.flushMicrotasks();
  const source = h.elements['routing-sim-source'];
  const destination = h.elements['routing-sim-destination'];
  const sourceEffort = h.elements['routing-sim-source-effort'];
  const destinationEffort = h.elements['routing-sim-destination-effort'];
  source.value = 'claude|Claude Opus 4.6';
  source.fire('change');
  destination.value = 'claude|Claude Sonnet 4.6';
  destination.fire('change');
  assert.equal(sourceEffort.value, 'medium');
  destinationEffort.value = 'max';
  h.elements['routing-sim-capability'].checked = false;
  h.elements['routing-sim-capability'].fire('change');
  h.simCalls()[1].resolveJson(makeOptionsPayload());
  await h.flushMicrotasks();
  h.elements['routing-sim-capability'].checked = true;
  h.elements['routing-sim-capability'].fire('change');
  h.simCalls()[2].resolveJson(makeCapabilityOptions());
  await h.flushMicrotasks();
  assert.equal(source.value, 'claude|Claude Opus 4.6');
  assert.equal(sourceEffort.value, 'medium');
  assert.equal(destinationEffort.value, 'max');
}

async function scenarioCapabilityEffortsDiscardedOnScopeChange() {
  const h = createHarness({restoredCapability: true});
  await h.start();
  h.usageCalls()[0].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  h.openTab(2);
  h.elements['routing-sim-toggle'].fire('click');
  h.simCalls()[0].resolveJson(makeCapabilityOptions());
  await h.flushMicrotasks();
  const source = h.elements['routing-sim-source'];
  const destination = h.elements['routing-sim-destination'];
  const destinationEffort = h.elements['routing-sim-destination-effort'];
  const capability = h.elements['routing-sim-capability'];
  source.value = 'claude|Claude Opus 4.6';
  source.fire('change');
  destination.value = 'claude|Claude Sonnet 4.6';
  destination.fire('change');
  destinationEffort.value = 'max';
  capability.checked = false;
  capability.fire('change');
  h.simCalls()[1].resolveJson(makeOptionsPayload());
  await h.flushMicrotasks();
  capability.checked = true;
  capability.fire('change');
  h.simCalls()[2].resolveJson(makeCapabilityOptions());
  await h.flushMicrotasks();
  assert.equal(destinationEffort.value, 'max');
  const keptDestination = destination.value;

  h.window.DashboardRoutingSimulator.setScope({tool: 'claude-code', timeRange: 'month'});
  capability.checked = false;
  capability.fire('change');
  h.simCalls()[4].resolveJson(makeOptionsPayload());
  await h.flushMicrotasks();
  assert.equal(destination.value, keptDestination);
  capability.checked = true;
  capability.fire('change');
  h.simCalls()[5].resolveJson(makeCapabilityOptions());
  await h.flushMicrotasks();
  assert.equal(destination.value, keptDestination);
  assert.equal(destinationEffort.value, 'high');
}

async function scenarioCollapseDuringModeToggleReloadsOptions() {
  const h = createHarness({restoredCapability: true});
  await h.start();
  h.usageCalls()[0].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  h.openTab(2);
  h.elements['routing-sim-toggle'].fire('click');
  h.simCalls()[0].resolveJson(makeCapabilityOptions());
  await h.flushMicrotasks();
  h.elements['routing-sim-capability'].checked = false;
  h.elements['routing-sim-capability'].fire('change');
  assert.doesNotMatch(h.simCalls()[1].url, /capability=true/);
  h.elements['routing-sim-toggle'].fire('click');
  assert.equal(h.simCalls()[1].aborted, true);
  h.elements['routing-sim-toggle'].fire('click');
  assert.equal(h.simCalls().length, 3);
  assert.doesNotMatch(h.simCalls()[2].url, /capability=true/);
  assert.equal(h.elements['routing-sim-calculate'].disabled, true);
  h.simCalls()[2].resolveJson(makeOptionsPayload());
  await h.flushMicrotasks();
  assert.equal(h.elements['routing-sim-calculate'].disabled, false);
  assert.doesNotMatch(h.elements['routing-sim-status'].textContent, /Loading/);
}

async function scenarioUnassessedKeepsCostOnlyBreakdown() {
  const h = createHarness({restoredCapability: true});
  await h.start();
  h.usageCalls()[0].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  h.openTab(2);
  h.elements['routing-sim-toggle'].fire('click');
  h.simCalls()[0].resolveJson(makeCapabilityOptions());
  await h.flushMicrotasks();
  h.elements['routing-sim-source'].value = 'claude|Claude Opus 4.6';
  h.elements['routing-sim-destination'].value = 'claude|Claude Sonnet 4.6';
  h.elements['routing-sim-form'].fire('submit');
  h.simCalls()[1].resolveJson({
    ok: true, status: 'ok', reasons: [], role: 'all',
    source: { canonical_model: 'Claude Opus 4.6' },
    destination: { canonical_model: 'Claude Sonnet 4.6' },
    is_identity: false,
    baseline_cost_usd: 12.0, simulated_cost_usd: 4.0, cost_delta_usd: -8.0, savings_usd: 8.0, savings_pct: 66.67,
    routed: { session_count: 2, call_count: 10, total_tokens: 500000, baseline_cost_usd: 12.0, simulated_cost_usd: 4.0, savings_usd: 8.0, savings_pct: 66.67 },
    untouched: { session_count: 0, call_count: 0, total_tokens: 0, cost_usd: 0.0 },
    excluded: { session_count: 0, call_count: 0, total_tokens: 0, by_reason: {}, models: [] },
    cost_complete: true,
    benchmark: { status: 'local', version: '5.0.2', fetched_at: null },
    legacy_benchmark: { status: 'fresh', version: '4.1', fetched_at: 1765000000 },
    estimate: {
      method: 'task', reason: null, source_name: 'Opus 4.6 (High)', destination_name: 'Sonnet 4.6 (High)',
      source_cost_per_task: 0.06, destination_cost_per_task: 0.02, estimated_tasks: 200,
    },
    assessment: { status: 'unassessed', reason: 'model_not_in_snapshot' },
  });
  await h.flushMicrotasks();
  const html = h.elements['routing-sim-results'].innerHTML;
  assert.equal(h.elements['routing-sim-results'].hidden, false);
  assert.ok(html.indexOf('Capability assessment unavailable') >= 0);
  assert.match(html, /Legacy fallback cost: \$4\.00/);
  assert.ok(html.indexOf('Capability assessment unavailable') < html.indexOf('Current cost'));
  assert.match(html, /Task cost/);
  assert.match(html, /Benchmarks by .*\(4\.1\)/);
  assert.match(html, /\+\$8\.00/);
  assert.match(html, /\+66\.7%|\+66\.67%/);
  assert.match(html, /Untouched/);
}

async function scenarioTinyAssessmentAmounts() {
  const h = createHarness({restoredCapability: true});
  await h.start();
  h.usageCalls()[0].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  h.openTab(2);
  h.elements['routing-sim-toggle'].fire('click');
  h.simCalls()[0].resolveJson(makeCapabilityOptions());
  await h.flushMicrotasks();
  h.elements['routing-sim-source'].value = 'claude|Claude Opus 4.6';
  h.elements['routing-sim-destination'].value = 'claude|Claude Sonnet 4.6';
  h.elements['routing-sim-form'].fire('submit');
  h.simCalls()[1].resolveJson({ok: true, excluded: {}, assessment: {
    status: 'comparable', baseline_cost_usd: 0.00001, estimated_cost_usd: 0.000004,
    estimated_cost_change: -0.000006, credited_savings_usd: 0.00000362, coding_gap: 0,
    intelligence_credit: 1, coding_credit: 1, final_credit: 1, limiting_factor: 'none', caveats: [],
    inputs: {source_effort: 'high', destination_effort: 'high', frontiercode_weight: 60},
    provenance: {source: 'synthetic', date: '2026-01-01', versions: {}}, coverage: {},
  }});
  await h.flushMicrotasks();
  const html = h.elements['routing-sim-results'].innerHTML;
  assert.match(html, /Credited routed savings<\/dt><dd class="stat__value">\$0\.00000362</);
  assert.match(html, /baseline<\/dt><dd class="stat__value">\$0\.00001</);
  assert.match(html, /Estimated routed cost<\/dt><dd class="stat__value">\$0\.000004</);
  assert.doesNotMatch(html, /\$0\.0000</);
}

async function scenarioWeightDragEndingOnStartValueRecalculates() {
  const h = createHarness({restoredCapability: true});
  await h.start();
  h.usageCalls()[0].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  h.openTab(2);
  h.elements['routing-sim-toggle'].fire('click');
  h.simCalls()[0].resolveJson(makeCapabilityOptions());
  await h.flushMicrotasks();
  h.elements['routing-sim-source'].value = 'claude|Claude Opus 4.6';
  h.elements['routing-sim-destination'].value = 'claude|Claude Sonnet 4.6';
  h.elements['routing-sim-form'].fire('submit');
  h.simCalls()[1].resolveJson({ok: true, excluded: {}, simulated_cost_usd: 1, assessment: {status: 'unassessed', reason: 'x'}});
  await h.flushMicrotasks();
  const results = h.elements['routing-sim-results'];
  const weight = h.elements['routing-sim-weight'];
  assert.equal(results.hidden, false);
  weight.value = '70';
  weight.fire('input');
  weight.value = '60';
  weight.fire('input');
  assert.equal(results.hidden, true);
  assert.equal(h.simCalls().length, 2);
  weight.fire('pointerup');
  assert.equal(h.simCalls().length, 3);
  assert.match(h.simCalls()[2].url, /frontiercode_weight=60/);
  weight.fire('change');
  weight.fire('blur');
  assert.equal(h.simCalls().length, 3);
  h.simCalls()[2].resolveJson({ok: true, excluded: {}, simulated_cost_usd: 1, assessment: {status: 'unassessed', reason: 'x'}});
  await h.flushMicrotasks();
  assert.equal(results.hidden, false);
  weight.value = '80';
  weight.fire('input');
  weight.fire('change');
  assert.equal(h.simCalls().length, 4);
}

const scenarios = {
  weightDragEndingOnStartValueRecalculates: scenarioWeightDragEndingOnStartValueRecalculates,
  tinyAssessmentAmounts: scenarioTinyAssessmentAmounts,
  unassessedKeepsCostOnlyBreakdown: scenarioUnassessedKeepsCostOnlyBreakdown,
  capabilityEffortsSurviveModeToggle: scenarioCapabilityEffortsSurviveModeToggle,
  capabilityEffortsDiscardedOnScopeChange: scenarioCapabilityEffortsDiscardedOnScopeChange,
  collapseDuringModeToggleReloadsOptions: scenarioCollapseDuringModeToggleReloadsOptions,
  capabilityOptions: scenarioCapabilityOptions,
  capabilityAssessment: scenarioCapabilityAssessment,
  lazyLoadAndSavings: scenarioLazyLoadAndSavings,
  increasedCostAndIdentity: scenarioIncreasedCostAndIdentity,
  resetsStaleFilterChangesAndErrors: scenarioResetsStaleFilterChangesAndErrors,
  monthlyAndLegacyProjection: scenarioMonthlyAndLegacyProjection,
  unpricedSourceAndObservedOnlyOptions: scenarioUnpricedSourceAndObservedOnlyOptions,
  taskCostAndBenchmarkStates: scenarioTaskCostAndBenchmarkStates,
  loaderDeferredHandoffAndRetry: scenarioLoaderDeferredHandoffAndRetry,
  sameScopePreservesSimulation: scenarioSameScopePreservesSimulation,
  todayOptionsRefreshAfterNewUsage: scenarioTodayOptionsRefreshAfterNewUsage,
  todaySimulationRefreshOnNewDay: scenarioTodaySimulationRefreshOnNewDay,
  reopenUsesLatestBenchmarkStatus: scenarioReopenUsesLatestBenchmarkStatus,
  loaderRestoresScopeAfterFailedRefresh: scenarioLoaderRestoresScopeAfterFailedRefresh,
};

Promise.resolve(scenarios[scenario]()).catch((err) => {
  console.error(err);
  process.exit(1);
});
"""


def _run_node(scenario: str, fixtures: dict | None = None) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for routing display tests")
    result = subprocess.run(
        [node, "-e", NODE_HARNESS, str(JS_DIR), scenario, json.dumps(fixtures or {})],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_index_html_has_accessible_routing_simulator() -> None:
    html = INDEX_HTML.read_text(encoding="utf-8")
    for token in (
        'id="routing-simulator"',
        'id="routing-sim-toggle"',
        'aria-expanded="false"',
        'aria-controls="routing-sim-panel"',
        'id="routing-sim-panel"',
        'role="region"',
        'aria-labelledby="routing-sim-toggle"',
        'id="routing-sim-form"',
        'for="routing-sim-source"',
        'id="routing-sim-source"',
        'for="routing-sim-role"',
        'id="routing-sim-role"',
        '<option value="all">',
        '<option value="driver">',
        '<option value="subagent">',
        'for="routing-sim-destination"',
        'id="routing-sim-destination"',
        'id="routing-sim-calculate"',
        'id="routing-sim-status"',
        'id="routing-sim-benchmark-note"',
        'id="routing-sim-error"',
        'role="alert"',
        'id="routing-sim-results"',
        'id="routing-sim-assumptions"',
        'src="/static/js/routing-simulator-loader.js"',
    ):
        assert token in html, f"Missing {token} in index.html"

    assert 'src="/static/js/routing-simulator.js"' not in html
    insights_start = html.index('id="panel-insights"')
    insights_end = html.index("</section>", insights_start)
    sim_pos = html.index('id="routing-simulator"')
    assert insights_start < sim_pos < insights_end
    assert html.index('src="/static/js/routing-simulator-loader.js"') < html.index('src="/static/js/dashboard.js"')

    assumptions = html.split('id="routing-sim-assumptions"', 1)[1].split("</p>", 1)[0].lower()
    for keyword in ("configuration stay unchanged", "cache", "attempts", "quality", "retry", "medium for gemini neon and gpt astra", "high for all other models", "regardless of recorded effort"):
        assert keyword in assumptions, f"Missing assumptions keyword {keyword!r}"


def test_lazy_load_and_savings_interaction() -> None:
    _run_node("lazyLoadAndSavings")


def test_increased_cost_displays_negative_savings_and_increase_label() -> None:
    _run_node("increasedCostAndIdentity")


def test_resets_stale_requests_filter_changes_and_errors() -> None:
    _run_node("resetsStaleFilterChangesAndErrors")


def test_monthly_projection_preference_and_legacy_fallback() -> None:
    _run_node("monthlyAndLegacyProjection")


def _routing_session(tool: str, session_id: str, model: str, tokens: int, **extra) -> dict:
    return {
        "id": session_id,
        "tool": tool,
        "model": model,
        "created_at": "2026-12-01T10:00:00Z",
        "activity_at": "2026-12-01T10:00:00Z",
        "uncached_input": tokens,
        "cached_input": 0,
        "cache_write": 0,
        "total_input": tokens,
        "output": 0,
        "total_tokens": tokens,
        "call_count": 2,
        **extra,
    }


def _real_unpriced_source_payloads() -> dict:
    """Generate real backend payloads for unpriced/reported/priced source selections."""
    unpriced = _routing_session(
        "antigravity", "agy-1", "gemini-default", 900_000,
        cost_available=False, pricing_status="unknown",
    )
    reported = _routing_session(
        "antigravity", "agy-2", "gemini-default", 100_000,
        reported_cost_usd=2.0, cost_cached_usd=2.0, cost_source="reported",
        pricing_status="reported",
    )
    opus = _routing_session("claude-code", "opus-1", "Claude Opus 4.6", 1_000_000)
    sonnet = _routing_session("claude-code", "sonnet-1", "Claude Sonnet 4.6", 500_000)

    def simulate(sessions: list[dict], source: str, role: str = "all") -> dict:
        return simulate_model_routing(
            sessions,
            source_model=source,
            role=role,
            destination_model="claude|Claude Sonnet 4.6",
            parents={},
        )

    mixed = [unpriced, opus, sonnet]
    qualified = "antigravity|gemini-default"
    return {
        "options": list_simulation_models(mixed),
        "unpriced_qualified_all": simulate(mixed, qualified),
        "unpriced_qualified_driver": simulate(mixed, qualified, "driver"),
        "reported_qualified": simulate([reported, opus, sonnet], qualified),
        "priced_with_unrelated_unpriced": simulate(mixed, "claude|Claude Opus 4.6"),
        "priced_role_no_match_with_unrelated_unpriced": simulate(
            mixed, "claude|Claude Opus 4.6", "subagent"
        ),
        "priced_genuine_no_match": simulate([opus, sonnet], "claude|Claude Opus 4.6", "subagent"),
    }


def test_unpriced_source_and_observed_only_destination_messages() -> None:
    _run_node("unpricedSourceAndObservedOnlyOptions", _real_unpriced_source_payloads())


def test_task_cost_fallback_attribution_and_key_instructions() -> None:
    _run_node("taskCostAndBenchmarkStates")


def test_routing_simulator_loader_defers_and_hands_off() -> None:
    _run_node("loaderDeferredHandoffAndRetry")


def test_same_scope_preserves_simulation() -> None:
    _run_node("sameScopePreservesSimulation")


def test_today_options_refresh_after_new_usage() -> None:
    _run_node("todayOptionsRefreshAfterNewUsage")


def test_today_simulation_refresh_on_new_day() -> None:
    _run_node("todaySimulationRefreshOnNewDay")


def test_reopen_uses_latest_benchmark_status() -> None:
    _run_node("reopenUsesLatestBenchmarkStatus")


def test_loader_restores_scope_after_failed_refresh() -> None:
    _run_node("loaderRestoresScopeAfterFailedRefresh")


def test_capability_assessment_controls_rendering_and_stale_results() -> None:
    _run_node("capabilityAssessment")
    html = INDEX_HTML.read_text(encoding="utf-8")
    for control in ("source-effort", "destination-effort", "weight"):
        assert f'for="routing-sim-{control}"' in html
    assert 'type="range" min="0" max="100"' in html
    assert 'id="routing-sim-capability-controls" class="routing-capability-controls" hidden' in html
    assert 'id="routing-sim-capability" autocomplete="off" checked' in html


def test_capability_options_restore_and_explain_snapshot() -> None:
    _run_node("capabilityOptions")


def test_capability_efforts_survive_mode_toggle() -> None:
    _run_node("capabilityEffortsSurviveModeToggle")


def test_capability_efforts_discarded_on_scope_change() -> None:
    _run_node("capabilityEffortsDiscardedOnScopeChange")


def test_collapse_during_mode_toggle_reloads_options() -> None:
    _run_node("collapseDuringModeToggleReloadsOptions")


def test_unassessed_scenario_keeps_cost_only_breakdown() -> None:
    _run_node("unassessedKeepsCostOnlyBreakdown")


def test_tiny_assessment_amounts_use_small_value_formatting() -> None:
    _run_node("tinyAssessmentAmounts")


def test_weight_drag_ending_on_start_value_recalculates() -> None:
    _run_node("weightDragEndingOnStartValueRecalculates")
