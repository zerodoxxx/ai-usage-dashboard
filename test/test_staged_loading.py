"""Client-side bill-first staged loading tests in a Node VM harness."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest


NODE_STAGED_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const [jsDir, scenario] = process.argv.slice(1);

function makeDeferred() {
  let resolve;
  let reject;
  const promise = new Promise((done, fail) => { resolve = done; reject = fail; });
  return { promise, resolve, reject };
}

async function flushMicrotasks() {
  for (let i = 0; i < 12; i += 1) await Promise.resolve();
  await new Promise((resolve) => setImmediate(resolve));
  for (let i = 0; i < 6; i += 1) await Promise.resolve();
}

function makeElement(id, tag = 'div', extra = {}) {
  const attrs = {};
  const classes = new Set();
  const listeners = {};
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
    options: [],
    innerHTML: '',
    textContent: '',
    clientWidth: 400,
    clientHeight: 200,
    offsetHeight: 20,
    tabIndex: 0,
    parentElement: null,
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
      for (const fn of (listeners[type] || [])) fn({ target: el, preventDefault() {}, ...event });
    },
    dispatchEvent() {},
    closest(selector) {
      if (selector === '[hidden]') return el.hidden ? el : null;
      if (selector === '.readout__row') return el.parentElement;
      if (selector.startsWith('section')) return el.parentElement;
      return null;
    },
    querySelector(selector) {
      if (selector === '.skyline__empty') {
        return el.children.flatMap((c) => [c, ...(c.children || [])]).find((c) => c.className === 'skyline__empty') || null;
      }
      if (selector === '.heatmap-calendar') return el.innerHTML.includes('heatmap-calendar') ? el : null;
      return null;
    },
    querySelectorAll(selector) {
      if (selector === '.heatmap-cell') return [];
      return [];
    },
    contains(other) { return el === other || el.children.includes(other); },
    append(...nodes) { nodes.forEach((n) => el.appendChild(n)); },
    appendChild(node) {
      if (node && typeof node === 'object') {
        node.parentElement = el;
        el.children.push(node);
      }
      return node;
    },
    replaceChildren(...nodes) {
      el.children = [];
      nodes.forEach((n) => el.appendChild(n));
    },
    remove() {},
    focus() {},
    getBoundingClientRect() { return { top: 0, bottom: 200, left: 0, right: 400, width: 400, height: 200 }; },
    getContext() {
      return {
        fillStyle: '#000000',
        clearRect() {},
        fillRect() {},
        beginPath() {},
        closePath() {},
        moveTo() {},
        lineTo() {},
        fill() {},
        stroke() {},
        save() {},
        restore() {},
        scale() {},
        setTransform() {},
      };
    },
    ...extra,
  };
  return el;
}

function createHarness({ useBillView = false, lazy = false, withoutCharts = false, stored = {}, realLanding = false } = {}) {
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
  ];
  for (const id of elementIds) {
    elements[id] = makeElement(id);
  }
  elements['auto-refresh-toggle'].checked = true;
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

  const haikuRow = makeElement('haiku-row', 'div');
  elements['readout-haiku'].closest = (sel) => (sel === '.readout__row' ? haikuRow : null);
  const trayHeatmap = makeElement('tray-heatmap', 'section');
  for (const id of ['daily-usage-heatmap', 'chart-daily', 'chart-cost-by-tool', 'chart-cache-trend', 'chart-hourly-activity', 'sparkline-burn']) {
    const parent = makeElement(`${id}-frame`, 'div');
    parent.closest = (sel) => (sel.startsWith('section') ? trayHeatmap : null);
    elements[id].parentElement = parent;
  }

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

  const metricButtons = ['cost', 'tokens', 'calls'].map((metric) => {
    const b = makeElement(`hm-${metric}`, 'button', { dataset: { metric } });
    return b;
  });
  elements['heatmap-metric'].querySelectorAll = () => metricButtons;
  const splitButtons = ['cost-tool', 'tokens-tool', 'tokens-model'].map((mode) => {
    const b = makeElement(`sp-${mode}`, 'button', { dataset: { mode } });
    return b;
  });
  elements['split-mode'] = makeElement('split-mode', 'div', { querySelectorAll: () => splitButtons, contains: () => false });
  const basisButtons = ['include', 'exclude'].map((basis) => {
    const b = makeElement(`hb-${basis}`, 'button', { dataset: { basis } });
    return b;
  });
  elements['haiku-basis'].querySelectorAll = () => basisButtons;

  const idleQueue = [];
  const timers = new Map();
  let nextTimerId = 1;
  const docListeners = {};
  const toasts = [];
  const fetchCalls = [];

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

  const odometerCalls = { boot: [], update: [], immediate: [] };
  class RollingOdometer {
    boot(v) { odometerCalls.boot.push(v); }
    update(v, immediate) {
      odometerCalls.update.push(v);
      if (immediate) odometerCalls.immediate.push(v);
    }
  }
  if (useBillView) {
    RollingOdometer.prototype.startLoading = function () { odometerCalls.loading = (odometerCalls.loading || 0) + 1; };
    RollingOdometer.prototype.stopLoading = function () { odometerCalls.stopped = (odometerCalls.stopped || 0) + 1; };
  }

  const spyCounts = {
    milestones: 0,
    receipt: 0,
    updateCharts: 0,
    updateHeatmap: 0,
    updateAnalytics: 0,
    updateComparison: 0,
    skylineUpdate: 0,
    linkedUpdate: 0,
  };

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
        headers: { ...(init.headers || {}) },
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
        resolve304(etag = null) {
          entry.settled = true;
          d.resolve({
            ok: false,
            status: 304,
            statusText: 'Not Modified',
            headers: { get: (name) => (name.toLowerCase() === 'etag' ? etag : null) },
            text: async () => '',
          });
        },
        resolveHttpError(status = 500, text = 'Server Error') {
          entry.settled = true;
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

  const receipt = elements.receipt = makeElement('receipt', 'section');
  const paper = makeElement('paper');
  const lines = makeElement('lines', 'ol');
  const summary = makeElement('summary');
  const rule = makeElement('rule');
  summary.querySelector = (selector) => selector === '.receipt__rule' ? rule : null;
  const empty = makeElement('empty');
  const pieces = {
    '.receipt__paper': paper, '.receipt__lines': lines,
    '.receipt__summary': summary, '.receipt__empty': empty,
  };
  receipt.querySelector = (key) => pieces[key] || null;
  const scrollHandlers = new Set();
  const lazyScripts = [];
  const placeholders = lazy ? ['/static/js/charts.js?v=1', '/static/js/skyline.js?v=2'].map((url) => ({
    removed: false,
    getAttribute: () => url,
    remove() { this.removed = true; },
  })) : [];
  const document = {
    readyState: 'loading',
    documentElement: makeElement('html', 'html'),
    body: makeElement('body', 'body'),
    head: { appendChild(script) { lazyScripts.push(script); } },
    activeElement: null,
    addEventListener(type, fn) {
      (docListeners[type] ||= []).push(fn);
    },
    getElementById: (id) => elements[id] || null,
    querySelector: (sel) => (sel === '.tray--heatmap' ? trayHeatmap : null),
    querySelectorAll: (sel) => {
      if (sel === '.details-tab') return tabs;
      if (sel === 'script[type="application/x-dashboard-lazy"]') return placeholders.filter((item) => !item.removed);
      return [];
    },
    createElement: (tag) => {
      const node = makeElement('node', tag);
      Object.defineProperty(node, 'firstElementChild', { get: () => node.children[0] || makeElement('dot') });
      return node;
    },
    dispatchEvent() {},
  };

  let pageActive = true;
  const activityListeners = new Set();

  const window = {
    innerWidth: 1200,
    innerHeight: 800,
    scrollY: 0,
    console,
    localStorage: {
      getItem(key) { return Object.hasOwn(stored, key) ? stored[key] : null; },
      setItem(key, value) { stored[key] = String(value); },
      removeItem(key) { delete stored[key]; },
    },
    matchMedia: () => ({ matches: false, addEventListener() {}, addListener() {} }),
    addEventListener(type, fn) { if (type === 'scroll') scrollHandlers.add(fn); },
    removeEventListener(type, fn) { if (type === 'scroll') scrollHandlers.delete(fn); },
    requestIdleCallback(cb) { idleQueue.push(cb); },
    requestAnimationFrame(cb) { idleQueue.push(cb); return 1; },
    cancelAnimationFrame() {},
    setTimeout: sandbox.setTimeout,
    clearTimeout: sandbox.clearTimeout,
    PageActivity: {
      isActive: () => pageActive,
      onChange(fn) {
        activityListeners.add(fn);
        return () => activityListeners.delete(fn);
      },
    },
    DashboardMilestones: { update() { spyCounts.milestones += 1; } },
    DashboardReceipt: { update() { spyCounts.receipt += 1; } },
    DashboardTables: {
      renderModelLedger() {},
      renderModelTable() {},
      renderSessionsTable() {},
    },
  };

  sandbox.window = window;
  sandbox.document = document;
  vm.createContext(sandbox);

  const scripts = ['utils', 'api', 'analytics', 'sparklines', 'charts', 'skyline', 'linked'];
  if (realLanding) scripts.push('receipt', 'allocation-targets');
  for (const name of scripts) {
    if (withoutCharts && name === 'charts') continue;
    vm.runInContext(fs.readFileSync(`${jsDir}/${name}.js`, 'utf8'), sandbox, { filename: `${name}.js` });
  }
  // Keep the existing scenarios focused on the legacy staged summary.
  if (!useBillView) delete window.DashboardApi.requestMonthBill;

  // Wrap public entry points to count invocations without replacing real implementations.
  const origUpdateCharts = window.DashboardCharts?.updateCharts;
  if (origUpdateCharts) window.DashboardCharts.updateCharts = (...args) => { spyCounts.updateCharts += 1; return origUpdateCharts(...args); };
  const origUpdateHeatmap = window.DashboardCharts?.updateHeatmap;
  const heatmapRenders = [];
  if (origUpdateHeatmap) window.DashboardCharts.updateHeatmap = (...args) => {
    spyCounts.updateHeatmap += 1;
    heatmapRenders.push(args[0].heatmap_daily);
    return origUpdateHeatmap(...args);
  };
  const origUpdateAnalytics = window.DashboardAnalytics.updateAnalytics;
  window.DashboardAnalytics.updateAnalytics = (...args) => { spyCounts.updateAnalytics += 1; return origUpdateAnalytics(...args); };
  const origUpdateComparison = window.DashboardAnalytics.updateComparison;
  window.DashboardAnalytics.updateComparison = (...args) => { spyCounts.updateComparison += 1; return origUpdateComparison(...args); };
  const origSkylineUpdate = window.DashboardSkyline.update;
  window.DashboardSkyline.update = (...args) => { spyCounts.skylineUpdate += 1; return origSkylineUpdate(...args); };
  const origLinkedUpdate = window.DashboardLinked.update;
  window.DashboardLinked.update = (...args) => { spyCounts.linkedUpdate += 1; return origLinkedUpdate(...args); };
  const origShowToast = window.DashboardUtils.showToast;
  window.DashboardUtils.showToast = (msg, type) => { toasts.push({ msg, type }); return origShowToast(msg, type); };

  vm.runInContext(fs.readFileSync(`${jsDir}/dashboard.js`, 'utf8'), sandbox, { filename: 'dashboard.js' });

  function flushIdle() {
    while (idleQueue.length > 0) idleQueue.shift()();
  }

  const isAutoRefreshTimer = (t) => Boolean(t.callback && t.callback.name === 'runAutoRefresh');
  const isStage2Timer = (t) => Boolean(
    t.callback && (t.callback.name === 'onStage2Timeout' || t.callback.name === 'onStage2Retry'),
  );

  async function firePoll() {
    const autoTimers = Array.from(timers.entries()).filter(([, t]) => isAutoRefreshTimer(t));
    assert.ok(autoTimers.length > 0, 'Expected scheduled auto-refresh timer');
    const [id, timer] = autoTimers[autoTimers.length - 1];
    timers.delete(id);
    timer.callback();
    await flushMicrotasks();
  }

  async function fireTimer(predicate) {
    const matching = Array.from(timers.entries()).filter(([, t]) => predicate(t));
    assert.ok(matching.length > 0, 'Expected matching scheduled timer');
    const [id, timer] = matching[0];
    timers.delete(id);
    timer.callback();
    await flushMicrotasks();
  }

  return {
    window,
    basisButtons,
    elements,
    radios,
    tabs,
    fetchCalls,
    heatmapRenders,
    inFlight: (predicate) => fetchCalls.filter((c) => !c.aborted && !c.settled && predicate(c.url)).length,
    odometerCalls,
    spyCounts,
    toasts,
    hasRefreshTimer: () => Array.from(timers.values()).some(isAutoRefreshTimer),
    secondaryTimerCount: () => Array.from(timers.values()).filter(isStage2Timer).length,
    start: async () => {
      for (const fn of (docListeners.DOMContentLoaded || [])) fn();
      await flushMicrotasks();
    },
    flushMicrotasks,
    flushIdle,
    firePoll,
    fireTimer,
    lazyScripts,
    placeholders,
    lines,
    summary,
    scroll() { for (const handler of [...scrollHandlers]) handler(); },
    hasDelay() { return [...timers.values()].some((timer) => timer.delay === 500); },
    selectTool(index) { radios[index].fire('click'); },
    selectRange(value) {
      elements['time-range-select'].value = value;
      elements['time-range-select'].fire('change', { target: { value } });
    },
    openTab(index) { tabs[index].fire('click'); },
    manualRefresh() { elements['refresh-btn'].fire('click'); },
    setActive(nextActive) {
      const next = Boolean(nextActive);
      if (next === pageActive) return;
      pageActive = next;
      for (const fn of activityListeners) fn(pageActive);
    },
    skylineEmptyText() {
      const empty = elements.skyline.querySelector('.skyline__empty');
      return empty ? empty.textContent : '';
    },
  };
}

function makeUsagePayload(overrides = {}) {
  return {
    tool: 'all',
    time_range: 'month',
    timezone: 'UTC',
    summary: {
      total_tokens: 1500,
      uncached_input: 1000,
      cached_input: 300,
      cache_write: 0,
      output: 200,
      cache_hit_rate: 23.08,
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
        key: 'codex|gpt-6-luna',
        tool: 'codex',
        provider: 'codex',
        model: 'gpt-6-luna',
        canonical_model: 'gpt-6-luna',
        total_tokens: 1500,
        uncached_input: 1000,
        cached_input: 300,
        output: 200,
        call_count: 5,
        est_cost_cached_usd: 12.5,
        cost_cached_usd: 12.5,
      },
    ],
    tool_costs: [{ tool: 'codex', cost_cached_usd: 12.5, total_tokens: 1500 }],
    timeline: [{ date: '2026-12-05', total_tokens: 1500, call_count: 5, cost_cached_usd: 12.5, cached_input: 300 }],
    timeline_by_model: { 'codex|gpt-6-luna': [{ total_tokens: 1500, call_count: 5, cost_cached_usd: 12.5, cached_input: 300 }] },
    timeline_by_tool: { codex: [{ total_tokens: 1500, call_count: 5, cost_cached_usd: 12.5, cached_input: 300 }] },
    hourly_timeline: Array.from({ length: 24 }, (_, hour) => ({
      hour, label: `${String(hour).padStart(2, '0')}:00`, total_tokens: hour === 10 ? 1500 : 0, call_count: hour === 10 ? 5 : 0, cost_cached_usd: hour === 10 ? 12.5 : 0,
    })),
    model_index: { 'codex|gpt-6-luna': { tool: 'codex', model: 'gpt-6-luna' } },
    unpriced_models: [],
    analytics: {
      active_days: 1,
      avg_cost_per_session_usd: 6.25,
      avg_tokens_per_session: 750,
      projected_30d_usd: 75.0,
      projection_basis: 'current_month_run_rate',
      peak_day: { date: '2026-12-05', call_count: 5, cost_cached_usd: 12.5 },
      top_sessions: [],
      comparison: null,
    },
    pricing: {
      'gpt-6-luna': { uncached_input: 1, cached_input: 0.1, output: 2 },
      __meta__: { source: 'litellm', stale: false, fetched_at: '2026-12-06T00:00:00Z' },
    },
    store: { database_exists: true, readable: true, providers: { codex: { sessions: 2, last_write_at: '2026-12-05T10:00:00Z' } } },
    ...overrides,
  };
}

function makeBillPayload(overrides = {}) {
  const payload = makeUsagePayload({
    deferred: ['comparison', 'heatmap', 'session_groups'],
    ...overrides,
  });
  delete payload.analytics.avg_cost_per_session_usd;
  delete payload.analytics.avg_tokens_per_session;
  delete payload.analytics.top_sessions;
  return payload;
}

function makeBillView() {
  const { tool, time_range, timezone, summary, store, analytics } = makeUsagePayload();
  return {
    view: 'bill', tool, time_range, timezone, summary, store,
    analytics: {
      monthly_projection_usd: 80,
      projected_30d_usd: analytics.projected_30d_usd,
      projection_basis: analytics.projection_basis,
    },
  };
}

function makeHeatmapFields() {
  return {
    heatmap_daily: [
      { date: '2026-12-04', total_tokens: 0, call_count: 0, cost_cached_usd: 0, cached_input: 0 },
      { date: '2026-12-05', total_tokens: 1500, call_count: 5, cost_cached_usd: 12.5, cached_input: 300 },
    ],
    heatmap_by_model: {
      'codex|gpt-6-luna': [
        { total_tokens: 0, call_count: 0, cost_cached_usd: 0, cached_input: 0 },
        { total_tokens: 1500, call_count: 5, cost_cached_usd: 12.5, cached_input: 300 },
      ],
    },
    heatmap_by_tool: {
      codex: [
        { total_tokens: 0, call_count: 0, cost_cached_usd: 0, cached_input: 0 },
        { total_tokens: 1500, call_count: 5, cost_cached_usd: 12.5, cached_input: 300 },
      ],
    },
  };
}

function makeComparison() {
  return {
    label: 'previous month',
    current: { cost_cached_usd: 12.5, total_tokens: 1500, call_count: 5 },
    previous: { cost_cached_usd: 10.0, total_tokens: 1000, call_count: 4, models: [] },
    change_pct: { cost_cached_usd: 25.0, total_tokens: 50.0, call_count: 25.0 },
  };
}

async function scenarioDeferredSessionGroupsArriveWithComparison() {
  const h = createHarness();
  await h.start();

  h.fetchCalls[0].resolveJson(
    makeBillPayload(),
    { etag: '"bill"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();
  assert.deepEqual(h.odometerCalls.boot, [12.5]);
  assert.equal(h.elements['analytics-avg-cost'].textContent, '–');
  assert.equal(h.elements['analytics-avg-tokens'].textContent, '–');
  assert.match(h.elements['top-sessions-table-body'].innerHTML, /Loading session details/);
  assert.match(h.fetchCalls[0].url, /defer=heatmap%2Ccomparison%2Csession_groups$/);
  assert.match(h.fetchCalls[1].url, /defer=comparison%2Csession_groups$/);

  h.fetchCalls[1].resolveJson(
    makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }),
    { etag: '"heatmap"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();
  assert.equal(h.fetchCalls.length, 2);
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /heatmap-calendar/);
  assert.match(h.elements['top-sessions-table-body'].innerHTML, /Loading session details/);

  h.openTab(2);
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 3);
  assert.doesNotMatch(h.fetchCalls[2].url, /defer=/);
  const full = makeFullPayload();
  full.analytics.top_sessions = [{ title: 'Grouped session', tool: 'codex', total_tokens: 1500, cost_cached_usd: 12.5 }];
  h.fetchCalls[2].resolveJson(full, { etag: '"full"' });
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 3);
  assert.equal(h.elements['analytics-avg-cost'].textContent, '$6.25');
  assert.equal(h.elements['analytics-avg-tokens'].textContent, '750');
  assert.match(h.elements['top-sessions-table-body'].innerHTML, /Grouped session/);
  assert.match(h.elements['comparison-content'].innerHTML, /Est\. cost/);
  assert.equal(h.spyCounts.updateAnalytics, 1);
  assert.equal(h.spyCounts.updateCharts, 1);
}

async function scenarioFullCalendarResponseIncludesSessionGroups() {
  const h = createHarness();
  await h.start();
  h.fetchCalls[0].resolveJson(makeBillPayload());
  await h.flushMicrotasks();

  const full = makeFullPayload();
  full.analytics.top_sessions = [{ title: 'Already loaded', tool: 'codex', cost_cached_usd: 12.5 }];
  h.fetchCalls[1].resolveJson(full, { etag: '"full"' });
  await h.flushMicrotasks();
  h.flushIdle();
  assert.equal(h.spyCounts.updateAnalytics, 1);
  assert.equal(h.spyCounts.updateCharts, 1);
  assert.match(h.elements['top-sessions-table-body'].innerHTML, /Already loaded/);

  h.openTab(2);
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 2);
  assert.match(h.elements['comparison-content'].innerHTML, /Est\. cost/);
}

const unsupportedSessionGroups = {
  detail: "Unsupported defer value: 'session_groups'. Expected one of: comparison, heatmap.",
};

async function scenarioOlderStagedServerRetriesUsingLegacyDefer() {
  const h = createHarness();
  await h.start();
  const firstBill = h.fetchCalls[0];
  assert.match(firstBill.url, /defer=heatmap%2Ccomparison%2Csession_groups$/);
  firstBill.resolveJson(unsupportedSessionGroups, { status: 400 });
  await h.flushMicrotasks();

  assert.equal(h.fetchCalls.length, 2);
  assert.match(h.fetchCalls[1].url, /defer=heatmap%2Ccomparison$/);
  assert.equal(h.fetchCalls[1].signal, firstBill.signal);
  h.fetchCalls[1].resolveJson(
    makeUsagePayload({ deferred: ['comparison', 'heatmap'] }),
    { etag: '"legacy-bill"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();
  assert.deepEqual(h.odometerCalls.boot, [12.5]);
  assert.equal(h.elements['analytics-avg-cost'].textContent, '$6.25');

  assert.equal(h.fetchCalls.length, 3);
  assert.match(h.fetchCalls[2].url, /defer=comparison$/);
  h.fetchCalls[2].resolveJson(
    makeUsagePayload({ ...makeHeatmapFields(), deferred: ['comparison'] }),
    { etag: '"legacy-calendar"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /heatmap-calendar/);
  assert.deepEqual(h.toasts, []);

  await h.firePoll();
  assert.equal(h.fetchCalls.length, 4);
  assert.match(h.fetchCalls[3].url, /defer=comparison$/);
  assert.match(h.fetchCalls[3].url, /allow_stale=true/);
  assert.equal(h.fetchCalls[3].headers['If-None-Match'], '"legacy-calendar"');
  h.fetchCalls[3].resolve304('"legacy-calendar"');
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 4);
}

async function scenarioLegacyRetryDropsConditionalValidator() {
  const h = createHarness();
  await h.start();
  h.fetchCalls[0].resolveJson(makeBillPayload());
  await h.flushMicrotasks();
  h.fetchCalls[1].resolveJson(
    makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }),
    { etag: '"new-calendar"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();

  await h.firePoll();
  assert.equal(h.fetchCalls.length, 3);
  assert.match(h.fetchCalls[2].url, /allow_stale=true/);
  assert.equal(h.fetchCalls[2].headers['If-None-Match'], '"new-calendar"');
  h.fetchCalls[2].resolveJson(unsupportedSessionGroups, { status: 400 });
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 4);
  assert.match(h.fetchCalls[3].url, /defer=comparison$/);
  assert.doesNotMatch(h.fetchCalls[3].url, /allow_stale=/);
  assert.equal(h.fetchCalls[3].headers['If-None-Match'], undefined);
  assert.equal(h.fetchCalls[3].signal, h.fetchCalls[2].signal);
}

async function scenarioUnrelatedBadRequestIsNotRetried() {
  const h = createHarness();
  await h.start();
  h.fetchCalls[0].resolveJson(makeFullPayload());
  await h.flushMicrotasks();
  h.manualRefresh();
  await h.flushMicrotasks();
  h.fetchCalls[1].resolveJson({ detail: 'Unsupported time range' }, { status: 400 });
  await h.flushMicrotasks();

  assert.equal(h.fetchCalls.length, 2);
  assert.equal(h.toasts.length, 1);
  assert.match(h.toasts[0].msg, /API error 400: .*Unsupported time range/);
}

async function scenarioBillThenStage2() {
  const h = createHarness();
  await h.start();

  assert.equal(h.fetchCalls.length, 1);
  assert.match(h.fetchCalls[0].url, /time_range=month/);
  assert.match(h.fetchCalls[0].url, /defer=heatmap%2Ccomparison%2Csession_groups$/);

  // Stage 1 lands: bill renders immediately; calendar and comparison show truthful placeholders.
  h.fetchCalls[0].resolveJson(makeBillPayload(), { etag: '"bill-1"' });
  await h.flushMicrotasks();
  h.flushIdle();

  assert.deepEqual(h.odometerCalls.boot, [12.5]);
  assert.deepEqual(h.odometerCalls.update, []);
  assert.equal(h.spyCounts.milestones, 1);
  assert.equal(h.spyCounts.receipt, 1);
  assert.equal(h.spyCounts.updateCharts, 1);
  assert.equal(h.spyCounts.updateAnalytics, 1);
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /Loading calendar…/);
  assert.equal(h.skylineEmptyText(), 'Loading calendar…');
  assert.match(h.elements['comparison-content'].innerHTML, /Loading comparison…/);

  // Stage 2 immediately fires with defer=comparison,session_groups.
  assert.equal(h.fetchCalls.length, 2);
  assert.match(h.fetchCalls[1].url, /defer=comparison%2Csession_groups$/);

  // Stage 2 resolves with matching bill subset: patches ONLY heatmap consumers, no second animations.
  h.fetchCalls[1].resolveJson(
    makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }),
    { etag: '"hm-1"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();

  assert.deepEqual(h.odometerCalls.boot, [12.5]);
  assert.deepEqual(h.odometerCalls.update, []);
  assert.equal(h.spyCounts.milestones, 1);
  assert.equal(h.spyCounts.receipt, 1);
  assert.equal(h.spyCounts.updateCharts, 1);
  assert.equal(h.spyCounts.updateAnalytics, 1);
  assert.equal(h.spyCounts.updateHeatmap, 1);
  assert.equal(h.spyCounts.skylineUpdate, 2);
  assert.equal(h.spyCounts.linkedUpdate, 2);
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /heatmap-calendar/);
  assert.doesNotMatch(h.elements['daily-usage-heatmap'].innerHTML, /Loading calendar/);

  // Manual refresh starts a new staged load; while its bill fetch is in flight, a scheduled poll is skipped.
  h.manualRefresh();
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 3);
  assert.match(h.fetchCalls[2].url, /defer=heatmap%2Ccomparison%2Csession_groups$/);
  await h.firePoll();
  assert.equal(h.fetchCalls.length, 3);
  h.fetchCalls[2].resolveJson(makeBillPayload(), { etag: '"bill-2"' });
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 4);
  assert.match(h.fetchCalls[3].url, /defer=comparison%2Csession_groups$/);
  h.fetchCalls[3].resolveJson(
    makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }),
    { etag: '"hm-2"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();
}

async function startBillView() {
  const h = createHarness({ useBillView: true });
  await h.start();
  assert.equal(h.odometerCalls.loading, 1);
  assert.equal(h.fetchCalls.length, 1);
  assert.match(h.fetchCalls[0].url, /tool=all&time_range=month&view=bill/);
  assert.doesNotMatch(h.fetchCalls[0].url, /allow_stale/);
  h.fetchCalls[0].resolveJson(makeBillView(), { etag: '"preview"' });
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 2);
  assert.match(h.fetchCalls[1].url, /view=summary.*defer=comparison%2Csession_groups$/);
  assert.deepEqual(h.fetchCalls[1].headers, {});
  assert.deepEqual(h.odometerCalls.immediate, [12.5]);
  assert.deepEqual(h.odometerCalls.boot, []);
  assert.match(h.elements['readout-burn'].textContent, /80\.00/);
  for (const id of ['models-count-badge', 'card-haiku-subtext']) {
    assert.equal(h.elements[id].textContent, 'Loading models…');
  }
  assert.equal(h.spyCounts.updateCharts, 0);
  assert.equal(h.spyCounts.updateAnalytics, 0);
  assert.equal(h.hasRefreshTimer(), true);
  return h;
}

async function scenarioInitialBillThenDetails() {
  const h = await startBillView();
  h.openTab(2);
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 3);
  assert.match(h.fetchCalls[2].url, /view=summary/);
  assert.doesNotMatch(h.fetchCalls[2].url, /defer|allow_stale/);
  h.fetchCalls[1].resolveJson(
    makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }),
    { etag: '"details"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();
  assert.deepEqual(h.odometerCalls.boot, []);
  assert.deepEqual(h.odometerCalls.update, [12.5]);
  assert.equal(h.spyCounts.updateCharts, 1);
  assert.equal(h.spyCounts.updateAnalytics, 1);
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /heatmap-calendar/);
  assert.equal(h.fetchCalls.length, 3);
  assert.equal(h.fetchCalls[2].aborted, false);
  h.openTab(0);
  await h.firePoll();
  assert.equal(h.fetchCalls[2].aborted, true);
  assert.match(h.fetchCalls[3].url, /allow_stale=true/);
  assert.deepEqual(h.fetchCalls[3].headers, { 'If-None-Match': '"details"' });
}

async function scenarioBillInsightsPending() {
  const h = await startBillView();
  h.openTab(2);
  await h.flushMicrotasks();
  const fullRequest = h.fetchCalls.find((call, index) => index > 0 && !/defer=/.test(call.url));
  assert.ok(fullRequest, 'Insights must start an independent full request');
  const full = makeUsagePayload({ ...makeHeatmapFields() });
  full.analytics.comparison = makeComparison();
  fullRequest.resolveJson(full, { etag: '"full"' });
  await h.flushMicrotasks();
  h.flushIdle();
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /heatmap-calendar/);
  assert.match(h.elements['comparison-content'].innerHTML, /Est\. cost/);
  assert.equal(h.fetchCalls[1].aborted, true);
}

async function scenarioBillInsightsDetailsFirst() {
  for (const changed of [false, true]) {
    const h = await startBillView();
    h.openTab(2);
    await h.flushMicrotasks();
    const details = makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] });
    if (changed) details.summary.cost_cached_usd = 19.75;
    h.fetchCalls[1].resolveJson(details, { etag: '"details"' });
    await h.flushMicrotasks();
    h.flushIdle();
    const full = makeUsagePayload({ ...makeHeatmapFields() });
    full.analytics.comparison = makeComparison();
    h.fetchCalls[2].resolveJson(full, { etag: '"full"' });
    await h.flushMicrotasks();
    h.flushIdle();
    if (changed) {
      assert.equal(h.odometerCalls.update.at(-1), 19.75);
      assert.equal(h.fetchCalls.length, 4);
      assert.doesNotMatch(h.fetchCalls[3].url, /defer=/);
      full.summary.cost_cached_usd = 19.75;
      h.fetchCalls[3].resolveJson(full, { etag: '"new-full"' });
      await h.flushMicrotasks();
      assert.equal(h.odometerCalls.update.at(-1), 19.75);
    } else {
      assert.equal(h.fetchCalls.length, 3);
    }
    assert.match(h.elements['comparison-content'].innerHTML, /Est\. cost/);
  }
}

async function scenarioBillInsightsPricingAfterClose() {
  const h = await startBillView();
  h.openTab(2);
  await h.flushMicrotasks();
  const old = makeUsagePayload({ ...makeHeatmapFields() });
  old.analytics.comparison = makeComparison();
  delete old.pricing;
  h.fetchCalls[2].resolveJson(old, { etag: '"old"' });
  await h.flushMicrotasks();
  const pricing = h.fetchCalls.find((call) => /\/api\/pricing/.test(call.url));
  assert.ok(pricing);
  h.openTab(0);
  h.openTab(2);
  await h.flushMicrotasks();
  const newerRequest = h.fetchCalls.filter((call) => /\/api\/usage\?/.test(call.url) && !/defer=/.test(call.url)).at(-1);
  assert.notEqual(newerRequest, h.fetchCalls[2]);
  const newer = makeUsagePayload({ ...makeHeatmapFields() });
  newer.summary.cost_cached_usd = 19.75;
  newer.analytics.comparison = makeComparison();
  newerRequest.resolveJson(newer, { etag: '"newer"' });
  await h.flushMicrotasks();
  h.flushIdle();
  assert.equal(h.odometerCalls.update.at(-1), 19.75);
  pricing.resolveJson(newer.pricing);
  await h.flushMicrotasks();
  h.flushIdle();
  assert.equal(h.odometerCalls.update.at(-1), 19.75);
}

async function scenarioBillInsightsPricingCloseOnly() {
  const h = await startBillView();
  h.openTab(2);
  await h.flushMicrotasks();
  const full = makeUsagePayload({ ...makeHeatmapFields() });
  full.analytics.comparison = makeComparison();
  const pricingData = full.pricing;
  delete full.pricing;
  h.fetchCalls[2].resolveJson(full, { etag: '"full"' });
  await h.flushMicrotasks();
  const pricing = h.fetchCalls.find((call) => /\/api\/pricing/.test(call.url));
  assert.ok(pricing);
  h.openTab(0);
  pricing.resolveJson(pricingData);
  await h.flushMicrotasks();
  h.flushIdle();
  assert.equal(h.spyCounts.updateCharts, 1);
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /heatmap-calendar/);
}

async function scenarioBillInsightsAfterDetailsFailure() {
  const h = await startBillView();
  for (let i = 1; i <= 3; i += 1) {
    h.fetchCalls[i].resolveHttpError();
    await h.flushMicrotasks();
    if (i < 3) await h.fireTimer((t) => t.callback?.name === 'onStage2Retry');
  }
  h.openTab(2);
  await h.flushMicrotasks();
  assert.ok(h.fetchCalls.some((call, index) => index > 0 && !/defer=/.test(call.url)));
}

async function scenarioBillSessionsBeforeBill() {
  const h = createHarness({ useBillView: true });
  await h.start();
  h.openTab(1);
  h.fetchCalls[0].resolveJson(makeBillView(), { etag: '"preview"' });
  await h.flushMicrotasks();
  const sessions = h.fetchCalls.filter((call) => /\/api\/usage\/sessions/.test(call.url));
  assert.equal(sessions.length, 1, 'Sessions must start as soon as the bill arrives');
  const details = h.fetchCalls.find((call) => /defer=/.test(call.url));
  details.resolveJson(makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }));
  await h.flushMicrotasks();
  h.flushIdle();
  assert.equal(sessions[0].aborted, false);
  assert.equal(h.fetchCalls.filter((call) => /\/api\/usage\/sessions/.test(call.url)).length, 1);
}

async function scenarioInitialBillDetailsFailure() {
  const h = await startBillView();
  for (let i = 1; i <= 3; i += 1) {
    h.fetchCalls[i].resolveHttpError();
    await h.flushMicrotasks();
    if (i < 3) await h.fireTimer((t) => t.callback?.name === 'onStage2Retry');
  }
  assert.deepEqual(h.odometerCalls.update, [12.5]);
  assert.match(h.elements['readout-burn'].textContent, /80\.00/);
  for (const id of ['models-count-badge', 'card-haiku-subtext']) {
    assert.equal(h.elements[id].textContent, 'Models unavailable');
  }
  assert.equal(h.spyCounts.updateCharts, 0);
  assert.match(h.toasts.at(-1)?.msg, /couldn.t load dashboard details/i);
  h.manualRefresh();
  await h.flushMicrotasks();
  for (const id of ['models-count-badge', 'card-haiku-subtext']) {
    assert.equal(h.elements[id].textContent, 'Loading models…');
  }
  assert.match(h.fetchCalls[4].url, /view=summary/);
  h.fetchCalls[4].resolveJson(makeUsagePayload({ ...makeHeatmapFields() }));
  await h.flushMicrotasks();
  assert.equal(h.spyCounts.updateCharts, 1);
}

async function scenarioInitialBillDetailsSuperseded() {
  const h = await startBillView();
  h.selectRange('7d');
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls[1].aborted, true);
  assert.match(h.fetchCalls[2].url, /time_range=7d&view=summary/);
  h.fetchCalls[1].resolveJson(makeUsagePayload({ ...makeHeatmapFields() }));
  const weekly = makeUsagePayload({ time_range: '7d' });
  weekly.summary.cost_cached_usd = 4;
  h.fetchCalls[2].resolveJson(weekly);
  await h.flushMicrotasks();
  assert.deepEqual(h.odometerCalls.update, [12.5, 4]);
  assert.deepEqual(h.odometerCalls.boot, []);
  assert.equal(h.spyCounts.updateCharts, 1);
}

async function scenarioInitialBillDisabledOrUnsupported() {
  for (const unsupported of [false, true]) {
    const h = createHarness({ useBillView: true });
    await h.start();
    assert.match(h.fetchCalls[0].url, /view=bill/);
    if (unsupported) {
      h.fetchCalls[0].resolveHttpError(422);
      await h.flushMicrotasks();
      assert.match(h.fetchCalls[1].url, /view=summary.*defer=heatmap%2Ccomparison%2Csession_groups$/);
    }
    const request = h.fetchCalls[unsupported ? 1 : 0];
    request.resolveJson(makeUsagePayload({ ...makeHeatmapFields() }));
    await h.flushMicrotasks();
    h.flushIdle();
    assert.equal(h.fetchCalls.length, unsupported ? 2 : 1);
    assert.deepEqual(h.odometerCalls.immediate, [12.5]);
    assert.equal(h.spyCounts.updateCharts, 1);
    assert.match(h.elements['daily-usage-heatmap'].innerHTML, /heatmap-calendar/);
  }
}

async function scenarioInitialBillFailureStopsLoading() {
  const h = createHarness({ useBillView: true });
  await h.start();
  assert.equal(h.odometerCalls.loading, 1);
  h.fetchCalls[0].resolveHttpError(422);
  await h.flushMicrotasks();
  h.fetchCalls[1].resolveHttpError(500);
  await h.flushMicrotasks();
  assert.equal(h.odometerCalls.stopped, 1);
}

async function scenarioInitialBillSupersededStopsLoading() {
  const h = createHarness({ useBillView: true });
  await h.start();
  h.selectRange('7d');
  await h.flushMicrotasks();
  assert.equal(h.odometerCalls.stopped, 1);
  h.fetchCalls[1].resolveJson(makeUsagePayload({ time_range: '7d' }));
  await h.flushMicrotasks();
  assert.equal(h.odometerCalls.stopped, 1);
}

async function scenarioInsightsGroupedSessions() {
  const h = createHarness();
  await h.start();

  const payload = makeUsagePayload({ deferred: ['comparison', 'heatmap'] });
  payload.analytics.top_sessions = [
    {
      title: 'Driver session', tool: 'codex', model: 'gpt-6-luna', activity_at: '2026-12-05T10:00:00Z',
      total_tokens: 900, cost_cached_usd: 3, cost_available: true, cost_partial: true,
      breakdown: [
        { title: 'Driver', tool: 'codex', model: 'gpt-6-luna', total_tokens: 600, cost_cached_usd: 2 },
        { title: 'Claude subagents', tool: 'claude-code', total_tokens: 300, cost_cached_usd: 1, cost_partial: true },
      ],
    },
    { title: 'Standalone session', tool: 'codex', total_tokens: 100, cost_cached_usd: 0.5, breakdown: [] },
  ];
  h.fetchCalls[0].resolveJson(payload);
  await h.flushMicrotasks();
  h.flushIdle();

  const html = h.elements['top-sessions-table-body'].innerHTML;
  const rows = Array.from(html.matchAll(/<tr([^>]*)>([\s\S]*?)<\/tr>/g));
  assert.deepEqual(rows.map((row) => row[1]), [
    ' class="session-row--parent"',
    ' class="session-row--detail"',
    ' class="session-row--detail session-row--last-detail"',
    '',
  ]);
  assert.match(rows[0][2], />Driver session<.*\$3\.00/s);
  assert.match(rows[0][2], /class="cell-sub"/);
  assert.match(rows[1][2], />Driver<.*<td>gpt-6-luna<\/td>.*>600<.*\$2\.00/s);
  assert.match(rows[2][2], />Claude subagents<.*>Claude Code<.*<td><\/td>.*>300<.*\$1\.00/s);
  assert.doesNotMatch(rows[1][2] + rows[2][2], /class="cell-sub"/);
  assert.match(rows[3][2], />Standalone session</);
  const partialChip = /<span class="chip"[^>]*>partial<\/span><\/td>/;
  assert.match(rows[0][2], partialChip);
  assert.match(rows[2][2], partialChip);
  assert.doesNotMatch(rows[1][2], partialChip);
  assert.doesNotMatch(rows[3][2], partialChip);
}

async function scenarioFilterChangeDiscardsStage2() {
  const h = createHarness();
  await h.start();

  h.fetchCalls[0].resolveJson(makeBillPayload(), { etag: '"bill-1"' });
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 2);
  const stage2Call = h.fetchCalls[1];
  assert.equal(stage2Call.aborted, false);

  // User switches filter to 7d while stage 2 is still in flight.
  h.selectRange('7d');
  await h.flushMicrotasks();

  assert.equal(stage2Call.aborted, true);
  assert.equal(h.fetchCalls.length, 3);
  assert.match(h.fetchCalls[2].url, /time_range=7d/);
  assert.doesNotMatch(h.fetchCalls[2].url, /defer=/);

  const full7d = makeUsagePayload({ time_range: '7d', ...makeHeatmapFields() });
  h.fetchCalls[2].resolveJson(full7d, { etag: '"7d-1"' });
  await h.flushMicrotasks();
  h.flushIdle();

  assert.equal(h.spyCounts.updateHeatmap, 0);
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /heatmap-calendar/);
}

async function scenarioMismatchedSubsetFullRender() {
  const h = createHarness();
  await h.start();

  h.fetchCalls[0].resolveJson(makeBillPayload(), { etag: '"bill-1"' });
  await h.flushMicrotasks();
  h.flushIdle();
  assert.equal(h.fetchCalls.length, 2);

  // Stage 2 reports changed bill (write landed: cost_cached_usd increased to 19.75).
  const changed = makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] });
  changed.summary.cost_cached_usd = 19.75;
  h.fetchCalls[1].resolveJson(changed, { etag: '"hm-2"' });
  await h.flushMicrotasks();
  h.flushIdle();

  // Full poll-style render ran across all components.
  assert.deepEqual(h.odometerCalls.boot, [12.5]);
  assert.deepEqual(h.odometerCalls.update, [19.75]);
  assert.equal(h.spyCounts.updateCharts, 2);
  assert.equal(h.spyCounts.updateAnalytics, 2);
  assert.equal(h.spyCounts.milestones, 2);
  assert.equal(h.spyCounts.receipt, 2);
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /heatmap-calendar/);
}

async function scenarioOldServerSingleRender() {
  const h = createHarness();
  await h.start();

  const fullPayload = makeUsagePayload({ ...makeHeatmapFields() });
  fullPayload.analytics.comparison = makeComparison();
  h.fetchCalls[0].resolveJson(fullPayload, { etag: '"full-old"' });
  await h.flushMicrotasks();
  h.flushIdle();

  assert.equal(h.fetchCalls.length, 1);
  assert.deepEqual(h.odometerCalls.boot, [12.5]);
  assert.equal(h.spyCounts.updateHeatmap, 0);
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /heatmap-calendar/);

  // Opening Insights on an old-server / kill-switched payload triggers no refetch.
  h.openTab(2);
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 1);
  assert.match(h.elements['comparison-content'].innerHTML, /previous month|Est\. cost/);
}

async function scenarioStage2FailureAndPollRetry() {
  const h = createHarness();
  await h.start();

  h.fetchCalls[0].resolveJson(makeBillPayload(), { etag: '"bill-1"' });
  await h.flushMicrotasks();
  h.flushIdle();
  assert.equal(h.fetchCalls.length, 2);

  // Stage 2 fails across bounded retries: bill stays intact, no error toast, calendar shows error state.
  h.fetchCalls[1].resolveHttpError(500, 'db busy');
  await h.flushMicrotasks();
  for (let retry = 0; retry < 2; retry += 1) {
    await h.fireTimer((t) => t.callback?.name === 'onStage2Retry');
    h.fetchCalls[2 + retry].resolveHttpError(500, 'db busy');
    await h.flushMicrotasks();
  }
  h.flushIdle();

  assert.equal(h.fetchCalls.length, 4);
  assert.deepEqual(h.toasts, []);
  assert.equal(h.elements['last-synced-badge'].dataset.state, 'ok');
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /Couldn't load calendar/);
  assert.equal(h.skylineEmptyText(), "Couldn't load calendar");

  // Next poll sends committed bill representation (defer=heatmap,comparison,session_groups) + ETag; 304 retries stage 2.
  await h.firePoll();
  assert.equal(h.fetchCalls.length, 5);
  assert.match(h.fetchCalls[4].url, /allow_stale=true/);
  assert.match(h.fetchCalls[4].url, /defer=heatmap%2Ccomparison%2Csession_groups$/);
  assert.equal(h.fetchCalls[4].headers['If-None-Match'], '"bill-1"');

  h.fetchCalls[4].resolve304('"bill-1"');
  await h.flushMicrotasks();

  assert.equal(h.fetchCalls.length, 6);
  assert.match(h.fetchCalls[5].url, /defer=comparison%2Csession_groups$/);
  h.fetchCalls[5].resolveJson(
    makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }),
    { etag: '"hm-1"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /heatmap-calendar/);
}

async function scenarioInsightsBeforeStage2OrderA() {
  // Stage 2 lands first, then Insights full response lands under same generation.
  const h = createHarness();
  await h.start();

  h.fetchCalls[0].resolveJson(makeBillPayload(), { etag: '"bill-1"' });
  await h.flushMicrotasks();
  h.flushIdle();
  assert.equal(h.fetchCalls.length, 2); // stage 2 in flight

  // Open Insights before stage 2 lands.
  h.openTab(2);
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 3);
  assert.equal(h.fetchCalls[1].aborted, false);
  assert.doesNotMatch(h.fetchCalls[2].url, /defer=/);

  // Stage 2 lands first.
  h.fetchCalls[1].resolveJson(
    makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }),
    { etag: '"hm-1"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /heatmap-calendar/);
  assert.match(h.elements['comparison-content'].innerHTML, /Loading comparison…/);

  // Insights lands second: patches only comparison, does not re-run animations/charts.
  const full = makeUsagePayload({ ...makeHeatmapFields() });
  full.analytics.comparison = makeComparison();
  h.fetchCalls[2].resolveJson(full, { etag: '"full-1"' });
  await h.flushMicrotasks();

  assert.deepEqual(h.odometerCalls.update, []);
  assert.equal(h.spyCounts.updateCharts, 1);
  assert.equal(h.spyCounts.updateAnalytics, 1);
  assert.equal(h.spyCounts.updateComparison, 1);
  assert.match(h.elements['comparison-content'].innerHTML, /Est\. cost/);

  // Poll now uses full representation + full ETag.
  await h.firePoll();
  assert.equal(h.fetchCalls.length, 4);
  assert.doesNotMatch(h.fetchCalls[3].url, /defer=/);
  assert.equal(h.fetchCalls[3].headers['If-None-Match'], '"full-1"');
}

async function scenarioInsightsBeforeStage2OrderB() {
  // Insights full response lands BEFORE stage 2.
  const h = createHarness();
  await h.start();

  h.fetchCalls[0].resolveJson(makeBillPayload(), { etag: '"bill-1"' });
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 2);

  h.openTab(2);
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 3);

  const full = makeUsagePayload({ ...makeHeatmapFields() });
  full.analytics.comparison = makeComparison();
  h.fetchCalls[2].resolveJson(full, { etag: '"full-1"' });
  await h.flushMicrotasks();
  h.flushIdle();

  assert.equal(h.fetchCalls[1].aborted, true);
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /heatmap-calendar/);
  assert.match(h.elements['comparison-content'].innerHTML, /Est\. cost/);
  assert.deepEqual(h.odometerCalls.update, []);

  // Polls are no longer blocked and use the full representation + ETag.
  await h.firePoll();
  assert.equal(h.fetchCalls.length, 4);
  assert.doesNotMatch(h.fetchCalls[3].url, /defer=/);
  assert.equal(h.fetchCalls[3].headers['If-None-Match'], '"full-1"');
}

async function scenarioInsightsFailureAndNonMonth() {
  const h = createHarness();
  await h.start();

  h.fetchCalls[0].resolveJson(makeBillPayload(), { etag: '"bill-1"' });
  await h.flushMicrotasks();
  h.fetchCalls[1].resolveJson(
    makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }),
    { etag: '"hm-1"' },
  );
  await h.flushMicrotasks();

  // Poll after stage 2 uses defer=comparison,session_groups and stage-2 ETag.
  await h.firePoll();
  assert.equal(h.fetchCalls.length, 3);
  assert.match(h.fetchCalls[2].url, /defer=comparison%2Csession_groups$/);
  assert.equal(h.fetchCalls[2].headers['If-None-Match'], '"hm-1"');
  h.fetchCalls[2].resolve304('"hm-1"');
  await h.flushMicrotasks();

  // Open Insights and fail it: bill stays, comparison shows error, next poll retries.
  h.openTab(2);
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 4);
  h.fetchCalls[3].reject(new Error('network down'));
  await h.flushMicrotasks();
  assert.deepEqual(h.toasts, []);
  assert.match(h.elements['comparison-content'].innerHTML, /Couldn't load comparison/);
  assert.match(h.elements['top-sessions-table-body'].innerHTML, /Couldn't load session details/);
  assert.equal(h.elements['analytics-avg-cost'].textContent, '–');

  await h.firePoll();
  assert.equal(h.fetchCalls.length, 5);
  h.fetchCalls[4].resolve304('"hm-1"');
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 6);
  const full = makeUsagePayload({ ...makeHeatmapFields() });
  full.analytics.comparison = makeComparison();
  h.fetchCalls[5].resolveJson(full, { etag: '"full-1"' });
  await h.flushMicrotasks();
  assert.match(h.elements['comparison-content'].innerHTML, /Est\. cost/);
  assert.equal(h.elements['analytics-avg-cost'].textContent, '$6.25');

  // Non-month ranges send no defer.
  for (const range of ['30d', '7d', '24h', 'all']) {
    const before = h.fetchCalls.length;
    h.selectRange(range);
    await h.flushMicrotasks();
    assert.equal(h.fetchCalls.length, before + 1);
    assert.doesNotMatch(h.fetchCalls[before].url, /defer=/);
    const nonMonth = makeUsagePayload({ time_range: range, ...makeHeatmapFields() });
    nonMonth.analytics.comparison = range === 'all' ? null : makeComparison();
    h.fetchCalls[before].resolveJson(nonMonth, { etag: `"${range}"` });
    await h.flushMicrotasks();
    assert.equal(h.fetchCalls.length, before + 1);
  }
}

async function scenarioStage2StaleGenerationDiscarded() {
  const h = createHarness();
  await h.start();

  // Complete initial boot with a full payload so activeUsageRequest clears and poll timer arms.
  const initialFull = makeUsagePayload({ ...makeHeatmapFields() });
  h.fetchCalls[0].resolveJson(initialFull, { etag: '"full-1"' });
  await h.flushMicrotasks();
  h.flushIdle();
  assert.equal(h.spyCounts.skylineUpdate, 1);

  // Poll starts generation 2; tab goes inactive before the bill resolves, deferring render.
  await h.firePoll();
  assert.equal(h.fetchCalls.length, 2);
  h.setActive(false);
  h.fetchCalls[1].resolveJson(makeBillPayload(), { etag: '"bill-2"' });
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 2);

  // Reactivation renders the deferred bill and starts stage 2 unawaited (activeUsageRequest is null).
  h.setActive(true);
  await h.flushMicrotasks();
  h.flushIdle();
  assert.equal(h.fetchCalls.length, 3);
  assert.match(h.fetchCalls[2].url, /defer=comparison%2Csession_groups$/);
  assert.equal(h.spyCounts.updateHeatmap, 0);
  assert.equal(h.spyCounts.skylineUpdate, 2);
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /Loading calendar…/);

  // A scheduled poll starts generation 3 without a user abort while gen 2 stage 2 is still in flight.
  await h.firePoll();
  assert.equal(h.fetchCalls.length, 4);
  assert.equal(h.fetchCalls[2].aborted, false);
  assert.match(h.fetchCalls[3].url, /defer=heatmap%2Ccomparison%2Csession_groups$/);

  // Old stage 2 resolves with matching bill subset and distinct heatmap data before gen 3 commits.
  const staleHeatmap = {
    heatmap_daily: [
      { date: '2026-12-03', total_tokens: 9999, call_count: 99, cost_cached_usd: 88.88, cached_input: 0 },
      { date: '2026-12-05', total_tokens: 1500, call_count: 5, cost_cached_usd: 12.5, cached_input: 300 },
    ],
    heatmap_by_model: {
      'codex|gpt-6-luna': [
        { total_tokens: 9999, call_count: 99, cost_cached_usd: 88.88, cached_input: 0 },
        { total_tokens: 1500, call_count: 5, cost_cached_usd: 12.5, cached_input: 300 },
      ],
    },
    heatmap_by_tool: {
      codex: [
        { total_tokens: 9999, call_count: 99, cost_cached_usd: 88.88, cached_input: 0 },
        { total_tokens: 1500, call_count: 5, cost_cached_usd: 12.5, cached_input: 300 },
      ],
    },
  };
  h.fetchCalls[2].resolveJson(
    makeBillPayload({ ...staleHeatmap, deferred: ['comparison', 'session_groups'] }),
    { etag: '"hm-stale"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();

  assert.equal(h.spyCounts.updateHeatmap, 0);
  assert.equal(h.spyCounts.skylineUpdate, 2);
  assert.equal(h.spyCounts.linkedUpdate, 2);
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /Loading calendar…/);
  assert.doesNotMatch(h.elements['daily-usage-heatmap'].innerHTML, /heatmap-calendar/);
  assert.equal(h.skylineEmptyText(), 'Loading calendar…');

  // Generation 3 commits cleanly afterwards.
  const freshFull = makeUsagePayload({ ...makeHeatmapFields() });
  freshFull.summary.cost_cached_usd = 25.0;
  h.fetchCalls[3].resolveJson(freshFull, { etag: '"full-3"' });
  await h.flushMicrotasks();
  h.flushIdle();

  assert.deepEqual(h.odometerCalls.update, [12.5, 25.0]);
  assert.equal(h.spyCounts.updateHeatmap, 0);
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /heatmap-calendar/);
}

async function scenarioPendingRenderStage2UsesProducingGeneration() {
  const h = createHarness();
  await h.start();

  const initialFull = makeUsagePayload({ ...makeHeatmapFields() });
  h.fetchCalls[0].resolveJson(initialFull, { etag: '"full-1"' });
  await h.flushMicrotasks();
  h.flushIdle();

  // Poll starts generation 2; page becomes inactive before the bill resolves, setting pendingRender.
  await h.firePoll();
  assert.equal(h.fetchCalls.length, 2);
  h.setActive(false);
  h.fetchCalls[1].resolveJson(makeBillPayload(), { etag: '"bill-2"' });
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 2);

  // User refresh starts generation 3 while inactive, clearing pendingRender before reactivation.
  h.manualRefresh();
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 3);

  // Reactivating does not issue stage 2 for the superseded pending payload.
  h.setActive(true);
  await h.flushMicrotasks();
  h.flushIdle();
  assert.equal(h.fetchCalls.length, 3);
  assert.equal(h.spyCounts.updateHeatmap, 0);

  // Generation 3 commits cleanly.
  const freshFull = makeUsagePayload({ ...makeHeatmapFields() });
  freshFull.summary.cost_cached_usd = 31.25;
  h.fetchCalls[2].resolveJson(freshFull, { etag: '"full-3"' });
  await h.flushMicrotasks();
  h.flushIdle();
  assert.deepEqual(h.odometerCalls.update, [31.25]);
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /heatmap-calendar/);
}

async function scenarioPoll304DuringInsightsComparison() {
  const h = createHarness();
  await h.start();

  h.fetchCalls[0].resolveJson(makeBillPayload(), { etag: '"bill-1"' });
  await h.flushMicrotasks();
  h.fetchCalls[1].resolveJson(
    makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }),
    { etag: '"hm-1"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();

  // Open Insights: comparison fetch (gen 1) starts in flight while activeUsageRequest is null.
  h.openTab(2);
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 3);
  assert.doesNotMatch(h.fetchCalls[2].url, /defer=/);
  assert.match(h.elements['comparison-content'].innerHTML, /Loading comparison…/);

  // Poll fires (gen 2) and gets 304 before gen 1 comparison resolves.
  await h.firePoll();
  assert.equal(h.fetchCalls.length, 4);
  assert.match(h.fetchCalls[3].url, /defer=comparison%2Csession_groups$/);
  h.fetchCalls[3].resolve304('"hm-1"');
  await h.flushMicrotasks();

  // Superseded gen 1 comparison is aborted and gen 2 comparison is started.
  assert.equal(h.fetchCalls[2].aborted, true);
  assert.equal(h.fetchCalls.length, 5);
  assert.doesNotMatch(h.fetchCalls[4].url, /defer=/);

  const full = makeUsagePayload({ ...makeHeatmapFields() });
  full.analytics.comparison = makeComparison();
  h.fetchCalls[4].resolveJson(full, { etag: '"full-2"' });
  await h.flushMicrotasks();

  assert.match(h.elements['comparison-content'].innerHTML, /Est\. cost/);
  assert.doesNotMatch(h.elements['comparison-content'].innerHTML, /Loading comparison/);

  // Next poll uses the full representation and ETag.
  await h.firePoll();
  assert.equal(h.fetchCalls.length, 6);
  assert.doesNotMatch(h.fetchCalls[5].url, /defer=/);
  assert.equal(h.fetchCalls[5].headers['If-None-Match'], '"full-2"');
}

async function scenarioPendingRenderReactivationWithInsightsOpen() {
  const h = createHarness();
  await h.start();

  const initialFull = makeUsagePayload({ ...makeHeatmapFields() });
  initialFull.analytics.comparison = makeComparison();
  h.fetchCalls[0].resolveJson(initialFull, { etag: '"full-1"' });
  await h.flushMicrotasks();
  h.flushIdle();

  // Open Insights, then start a poll and deactivate tab before it resolves.
  h.openTab(2);
  await h.firePoll();
  assert.equal(h.fetchCalls.length, 2);
  h.setActive(false);
  h.fetchCalls[1].resolveJson(makeBillPayload(), { etag: '"bill-2"' });
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 2);

  // Reactivating renders pendingRender and starts both comparison and stage 2 heatmap fetches.
  h.setActive(true);
  await h.flushMicrotasks();
  h.flushIdle();
  assert.match(h.elements['comparison-content'].innerHTML, /Loading comparison…/);
  assert.equal(h.fetchCalls.length, 4);
  const tailUrls = h.fetchCalls.slice(2).map((c) => c.url);
  assert.ok(tailUrls.some((u) => !u.includes('defer=')), 'Expected comparison fetch without defer');
  assert.ok(tailUrls.some((u) => /defer=comparison%2Csession_groups$/.test(u)), 'Expected stage-2 heatmap fetch with defer=comparison,session_groups');

  const compCall = h.fetchCalls.slice(2).find((c) => !c.url.includes('defer='));
  const hmCall = h.fetchCalls.slice(2).find((c) => /defer=comparison%2Csession_groups$/.test(c.url));
  hmCall.resolveJson(
    makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }),
    { etag: '"hm-2"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /heatmap-calendar/);

  const full = makeUsagePayload({ ...makeHeatmapFields() });
  full.analytics.comparison = makeComparison();
  compCall.resolveJson(full, { etag: '"full-2"' });
  await h.flushMicrotasks();
  assert.match(h.elements['comparison-content'].innerHTML, /Est\. cost/);
  assert.doesNotMatch(h.elements['comparison-content'].innerHTML, /Loading comparison/);
}

async function scenarioPoll304DuringPendingRenderStage2Heatmap() {
  const h = createHarness();
  await h.start();

  const initialFull = makeUsagePayload({ ...makeHeatmapFields() });
  h.fetchCalls[0].resolveJson(initialFull, { etag: '"full-1"' });
  await h.flushMicrotasks();
  h.flushIdle();

  // Poll gen 2 resolves while inactive -> pendingRender -> reactivation launches stage 2 unawaited.
  await h.firePoll();
  h.setActive(false);
  h.fetchCalls[1].resolveJson(makeBillPayload(), { etag: '"bill-2"' });
  await h.flushMicrotasks();
  h.setActive(true);
  await h.flushMicrotasks();
  h.flushIdle();
  assert.equal(h.fetchCalls.length, 3);
  assert.match(h.fetchCalls[2].url, /defer=comparison%2Csession_groups$/);

  // Poll gen 3 fires and gets 304 before gen 2 stage 2 resolves.
  await h.firePoll();
  assert.equal(h.fetchCalls.length, 4);
  h.fetchCalls[3].resolve304('"bill-2"');
  await h.flushMicrotasks();

  // Superseded gen 2 stage 2 is aborted and gen 3 stage 2 restarts and patches heatmap.
  assert.equal(h.fetchCalls[2].aborted, true);
  assert.equal(h.fetchCalls.length, 5);
  assert.match(h.fetchCalls[4].url, /defer=comparison%2Csession_groups$/);
  h.fetchCalls[4].resolveJson(
    makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }),
    { etag: '"hm-3"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /heatmap-calendar/);
}


async function scenarioFullResponseRefreshesAppliedHeatmap() {
  const h = createHarness();
  await h.start();
  h.fetchCalls[0].resolveJson(makeBillPayload(), { etag: '"bill-a"' });
  await h.flushMicrotasks();
  h.fetchCalls[1].resolveJson(
    makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }),
    { etag: '"calendar-a"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();
  assert.equal(h.spyCounts.updateHeatmap, 1);
  h.openTab(2);
  await h.flushMicrotasks();

  // Calendar-only change: bill subset equal, heatmap content differs.
  const newer = makeUsagePayload({ ...makeHeatmapFields() });
  newer.analytics.comparison = makeComparison();
  for (const day of [newer.heatmap_daily[0], newer.heatmap_by_model['codex|gpt-6-luna'][0], newer.heatmap_by_tool.codex[0]]) {
    day.total_tokens = 99;
    day.call_count = 1;
    day.cost_cached_usd = 2;
  }
  h.fetchCalls[2].resolveJson(newer, { etag: '"full-b"' });
  await h.flushMicrotasks();
  h.flushIdle();
  assert.equal(h.spyCounts.updateHeatmap, 2);
  assert.equal(h.heatmapRenders[1][0].total_tokens, 99);
  assert.match(h.elements['comparison-content'].innerHTML, /Est\. cost/);

  await h.firePoll();
  assert.equal(h.fetchCalls[3].headers['If-None-Match'], '"full-b"');
  h.fetchCalls[3].resolve304('"full-b"');
  await h.flushMicrotasks();
  h.flushIdle();
  assert.equal(h.spyCounts.updateHeatmap, 2);
  assert.equal(h.heatmapRenders[h.heatmapRenders.length - 1][0].total_tokens, 99);
}

async function scenarioFullResponseUnchangedHeatmapNoRerender() {
  const h = createHarness();
  await h.start();
  h.fetchCalls[0].resolveJson(makeBillPayload(), { etag: '"bill-a"' });
  await h.flushMicrotasks();
  h.fetchCalls[1].resolveJson(
    makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }),
    { etag: '"calendar-a"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();
  h.openTab(2);
  await h.flushMicrotasks();
  const full = makeUsagePayload({ ...makeHeatmapFields() });
  full.analytics.comparison = makeComparison();
  h.fetchCalls[2].resolveJson(full, { etag: '"full-a"' });
  await h.flushMicrotasks();
  h.flushIdle();
  assert.equal(h.spyCounts.updateHeatmap, 1);
  assert.match(h.elements['comparison-content'].innerHTML, /Est\. cost/);
}

async function openInsightsWithComparisonInFlight(h) {
  await h.start();
  h.fetchCalls[0].resolveJson(makeBillPayload(), { etag: '"bill"' });
  await h.flushMicrotasks();
  h.fetchCalls[1].resolveJson(
    makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }),
    { etag: '"calendar"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();
  h.openTab(2);
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 3);
  assert.doesNotMatch(h.fetchCalls[2].url, /defer=/);
}

const isComparisonUrl = (url) => !/defer=/.test(url);

function makeFullPayload() {
  const full = makeUsagePayload({ ...makeHeatmapFields() });
  full.analytics.comparison = makeComparison();
  return full;
}

async function runFailedPollRelaunch({ fail, autoRefreshOff = false, staleResolvesFirst = false }) {
  const h = createHarness();
  await openInsightsWithComparisonInFlight(h);
  await h.firePoll();
  assert.equal(h.fetchCalls.length, 4);
  assert.match(h.fetchCalls[3].url, /defer=comparison%2Csession_groups$/);
  if (autoRefreshOff) {
    h.elements['auto-refresh-toggle'].checked = false;
    h.elements['auto-refresh-toggle'].fire('change');
  }
  if (staleResolvesFirst) {
    // Stale-generation comparison arrives while the poll is still pending: discarded.
    h.fetchCalls[2].resolveJson(makeFullPayload(), { etag: '"full-stale"' });
    await h.flushMicrotasks();
    assert.match(h.elements['comparison-content'].innerHTML, /Loading comparison…/);
  }
  fail(h.fetchCalls[3]);
  await h.flushMicrotasks();

  // A new comparison request exists for the current generation; never more than one in flight.
  assert.equal(h.fetchCalls.length, 5);
  assert.doesNotMatch(h.fetchCalls[4].url, /defer=/);
  assert.equal(h.inFlight(isComparisonUrl), 1);
  h.fetchCalls[4].resolveJson(makeFullPayload(), { etag: '"full-new"' });
  await h.flushMicrotasks();
  h.flushIdle();
  assert.match(h.elements['comparison-content'].innerHTML, /Est\. cost/);
  assert.doesNotMatch(h.elements['comparison-content'].innerHTML, /Loading comparison/);
  assert.equal(h.inFlight(() => true), 0);
  assert.equal(h.fetchCalls.length, 5);
}

const scenarioFailedPollRelaunchesComparison500 = () => runFailedPollRelaunch({ fail: (c) => c.resolveHttpError(500) });
const scenarioFailedPollRelaunchesComparisonNetwork = () => runFailedPollRelaunch({ fail: (c) => c.reject(new TypeError('Failed to fetch')) });
const scenarioFailedPollRelaunchesComparisonRefreshOff = () => runFailedPollRelaunch({ fail: (c) => c.resolveHttpError(503), autoRefreshOff: true });
const scenarioFailedPollRelaunchesComparisonStaleFirst = () => runFailedPollRelaunch({ fail: (c) => c.resolveHttpError(500), staleResolvesFirst: true });

async function scenarioFailedManualRefreshRelaunchesStage2() {
  const h = createHarness();
  await h.start();
  h.fetchCalls[0].resolveJson(makeBillPayload(), { etag: '"bill"' });
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 2);
  assert.match(h.fetchCalls[1].url, /defer=comparison%2Csession_groups$/);
  h.manualRefresh();
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls[1].aborted, true);
  assert.equal(h.fetchCalls.length, 3);
  h.fetchCalls[2].resolveHttpError(500);
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 4);
  assert.match(h.fetchCalls[3].url, /defer=comparison%2Csession_groups$/);
  assert.equal(h.inFlight((u) => /defer=comparison%2Csession_groups$/.test(u)), 1);
  h.fetchCalls[3].resolveJson(
    makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }),
    { etag: '"calendar"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();
  assert.equal(h.spyCounts.updateHeatmap, 1);
}

async function scenarioProjectionDriftNoRerender() {
  const h = createHarness();
  await h.start();
  h.fetchCalls[0].resolveJson(makeBillPayload(), { etag: '"bill-d"' });
  await h.flushMicrotasks();
  h.flushIdle();

  // Same usage, server clock advanced between stages: projections drift by a hair.
  const drifted = makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] });
  drifted.analytics.projected_30d_usd = 75.000312;
  drifted.analytics.monthly_projection_usd = 75.000312;
  h.fetchCalls[1].resolveJson(drifted, { etag: '"hm-d"' });
  await h.flushMicrotasks();
  h.flushIdle();

  assert.deepEqual(h.odometerCalls.update, []);
  assert.equal(h.spyCounts.updateCharts, 1);
  assert.equal(h.spyCounts.updateAnalytics, 1);
  assert.equal(h.spyCounts.updateHeatmap, 1);
}

async function scenarioProjectionDriftWithUsageChangeRerender() {
  const h = createHarness();
  await h.start();
  h.fetchCalls[0].resolveJson(makeBillPayload(), { etag: '"bill-e"' });
  await h.flushMicrotasks();
  h.flushIdle();

  const changed = makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] });
  changed.summary.cost_cached_usd = 19.75;
  changed.analytics.projected_30d_usd = 118.5;
  changed.analytics.monthly_projection_usd = 118.5;
  h.fetchCalls[1].resolveJson(changed, { etag: '"hm-e"' });
  await h.flushMicrotasks();
  h.flushIdle();

  assert.deepEqual(h.odometerCalls.update, [19.75]);
  assert.equal(h.spyCounts.updateCharts, 2);
  assert.equal(h.spyCounts.updateAnalytics, 2);
}

async function scenarioPendingCalendarDoesNotBlockRefresh() {
  const h = createHarness();
  await h.start();

  // Stage 1 bill lands while stage 2 calendar stays pending.
  h.fetchCalls[0].resolveJson(makeBillPayload(), { etag: '"bill-1"' });
  await h.flushMicrotasks();
  h.flushIdle();

  assert.deepEqual(h.odometerCalls.boot, [12.5]);
  assert.equal(h.fetchCalls.length, 2);
  assert.match(h.fetchCalls[1].url, /defer=comparison%2Csession_groups$/);
  assert.equal(h.fetchCalls[1].settled, false);
  assert.equal(h.hasRefreshTimer(), true);

  // Scheduled poll runs even though stage 2 calendar is still pending.
  await h.firePoll();
  assert.equal(h.fetchCalls.length, 3);
  assert.match(h.fetchCalls[2].url, /allow_stale=true/);
  assert.match(h.fetchCalls[2].url, /defer=heatmap%2Ccomparison%2Csession_groups$/);
  assert.equal(h.fetchCalls[2].headers['If-None-Match'], '"bill-1"');

  // 304 not-modified also keeps refresh timer scheduled independent of the resumed calendar fetch.
  h.fetchCalls[2].resolve304('"bill-1"');
  await h.flushMicrotasks();
  assert.equal(h.hasRefreshTimer(), true);
  assert.equal(h.fetchCalls.length, 4);
  assert.match(h.fetchCalls[3].url, /defer=comparison%2Csession_groups$/);

  // Stale gen-1 calendar arriving later is ignored.
  const staleHeatmap = makeHeatmapFields();
  staleHeatmap.heatmap_daily[0].total_tokens = 8888;
  h.fetchCalls[1].resolveJson(
    makeBillPayload({ ...staleHeatmap, deferred: ['comparison', 'session_groups'] }),
    { etag: '"hm-stale"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();
  assert.equal(h.spyCounts.updateHeatmap, 0);

  // Gen-2 calendar resolves cleanly.
  h.fetchCalls[3].resolveJson(
    makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }),
    { etag: '"hm-2"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();
  assert.equal(h.spyCounts.updateHeatmap, 1);
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /heatmap-calendar/);
}

async function scenarioCalendarTimeoutRetryAndError() {
  const h = createHarness();
  await h.start();

  h.fetchCalls[0].resolveJson(makeBillPayload(), { etag: '"bill-1"' });
  await h.flushMicrotasks();
  h.flushIdle();
  assert.equal(h.fetchCalls.length, 2);
  assert.equal(h.hasRefreshTimer(), true);

  const isTimeoutTimer = (t) => t.callback?.name === 'onStage2Timeout';
  const isBackoffTimer = (t) => t.callback?.name === 'onStage2Retry';

  // Attempt 0 times out -> aborts attempt 0 and waits for backoff before retry 1.
  await h.fireTimer(isTimeoutTimer);
  assert.equal(h.fetchCalls[1].aborted, true);
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /Loading calendar…/);

  await h.fireTimer(isBackoffTimer);
  assert.equal(h.fetchCalls.length, 3);
  assert.match(h.fetchCalls[2].url, /defer=comparison%2Csession_groups$/);

  // Attempt 1 times out -> waits for backoff before final retry 2.
  await h.fireTimer(isTimeoutTimer);
  assert.equal(h.fetchCalls[2].aborted, true);
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /Loading calendar…/);

  await h.fireTimer(isBackoffTimer);
  assert.equal(h.fetchCalls.length, 4);
  assert.match(h.fetchCalls[3].url, /defer=comparison%2Csession_groups$/);

  // Attempt 2 times out -> bounded retries exhausted, enters deferred error state without toast.
  await h.fireTimer(isTimeoutTimer);
  h.flushIdle();
  assert.equal(h.fetchCalls[3].aborted, true);
  assert.equal(h.fetchCalls.length, 4);
  assert.equal(h.secondaryTimerCount(), 0);
  assert.deepEqual(h.toasts, []);
  assert.equal(h.elements['last-synced-badge'].dataset.state, 'ok');
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /Couldn't load calendar/);
  assert.equal(h.skylineEmptyText(), "Couldn't load calendar");
  assert.equal(h.hasRefreshTimer(), true);

  // Next poll still runs and recovers via 304 -> stage 2 retry.
  await h.firePoll();
  assert.equal(h.fetchCalls.length, 5);
  h.fetchCalls[4].resolve304('"bill-1"');
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 6);
  h.fetchCalls[5].resolveJson(
    makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }),
    { etag: '"hm-recovered"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /heatmap-calendar/);
}

async function scenarioPollAfterClosingInsightsDefersComparison() {
  const h = createHarness();
  await h.start();

  h.fetchCalls[0].resolveJson(makeBillPayload(), { etag: '"bill-1"' });
  await h.flushMicrotasks();
  h.fetchCalls[1].resolveJson(
    makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }),
    { etag: '"hm-1"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();

  // Open Insights: comparison loads, committing full format + ETag.
  h.openTab(2);
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 3);
  assert.doesNotMatch(h.fetchCalls[2].url, /defer=/);
  h.fetchCalls[2].resolveJson(makeFullPayload(), { etag: '"full-1"' });
  await h.flushMicrotasks();
  assert.match(h.elements['comparison-content'].innerHTML, /Est\. cost/);

  // Poll while Insights is open still uses full format + full ETag.
  await h.firePoll();
  assert.equal(h.fetchCalls.length, 4);
  assert.doesNotMatch(h.fetchCalls[3].url, /defer=/);
  assert.equal(h.fetchCalls[3].headers['If-None-Match'], '"full-1"');
  h.fetchCalls[3].resolve304('"full-1"');
  await h.flushMicrotasks();

  // Switch back to Models (close Insights): next poll must defer comparison and drop old full ETag.
  h.openTab(0);
  await h.firePoll();
  assert.equal(h.fetchCalls.length, 5);
  assert.match(h.fetchCalls[4].url, /defer=comparison%2Csession_groups$/);
  assert.equal(h.fetchCalls[4].headers['If-None-Match'], undefined);

  h.fetchCalls[4].resolveJson(
    makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }),
    { etag: '"hm-2"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();
  assert.equal(h.fetchCalls.length, 5);
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /heatmap-calendar/);
  assert.match(h.elements['comparison-content'].innerHTML, /Loading comparison…/);

  // Subsequent poll while Insights stays closed uses defer=comparison,session_groups and its matching ETag.
  await h.firePoll();
  assert.equal(h.fetchCalls.length, 6);
  assert.match(h.fetchCalls[5].url, /defer=comparison%2Csession_groups$/);
  assert.equal(h.fetchCalls[5].headers['If-None-Match'], '"hm-2"');
  h.fetchCalls[5].resolve304('"hm-2"');
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 6);

  // Reopening Insights triggers deferred comparison load again.
  h.openTab(2);
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 7);
  assert.doesNotMatch(h.fetchCalls[6].url, /defer=/);
  h.fetchCalls[6].resolveJson(makeFullPayload(), { etag: '"full-2"' });
  await h.flushMicrotasks();
  assert.match(h.elements['comparison-content'].innerHTML, /Est\. cost/);
}

async function scenarioPollAfterClosingInsightsRequiresFreshOnFormatSwitch() {
  const h = createHarness();
  await h.start();

  // Initial staged load at $12.50 (stage 1 + stage 2 heatmap).
  h.fetchCalls[0].resolveJson(makeBillPayload(), { etag: '"bill-1"' });
  await h.flushMicrotasks();
  h.fetchCalls[1].resolveJson(
    makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }),
    { etag: '"hm-1"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();
  assert.deepEqual(h.odometerCalls.boot, [12.5]);

  // Open Insights: full response arrives with updated bill $19.75, committing defer=null.
  h.openTab(2);
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 3);
  const updatedFull = makeFullPayload();
  updatedFull.summary.cost_cached_usd = 19.75;
  h.fetchCalls[2].resolveJson(updatedFull, { etag: '"full-1"' });
  await h.flushMicrotasks();
  h.flushIdle();
  assert.deepEqual(h.odometerCalls.update, [19.75]);

  // Close Insights and fire a poll: it switches from defer=null to defer=comparison,session_groups,
  // so it must drop the old ETag AND omit allow_stale=true to avoid serving an older cached $12.50 response.
  h.openTab(0);
  await h.firePoll();
  assert.equal(h.fetchCalls.length, 4);
  assert.match(h.fetchCalls[3].url, /defer=comparison%2Csession_groups$/);
  assert.equal(h.fetchCalls[3].headers['If-None-Match'], undefined);
  assert.doesNotMatch(h.fetchCalls[3].url, /allow_stale=true/);

  // Fresh defer=comparison,session_groups response keeps the $19.75 bill and commits its format + ETag.
  const freshStaged = makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] });
  freshStaged.summary.cost_cached_usd = 19.75;
  h.fetchCalls[3].resolveJson(freshStaged, { etag: '"hm-2"' });
  await h.flushMicrotasks();
  h.flushIdle();
  assert.deepEqual(h.odometerCalls.update, [19.75, 19.75]);

  // Next poll stays on defer=comparison,session_groups (same format), so allow_stale=true and If-None-Match resume.
  await h.firePoll();
  assert.equal(h.fetchCalls.length, 5);
  assert.match(h.fetchCalls[4].url, /allow_stale=true/);
  assert.match(h.fetchCalls[4].url, /defer=comparison%2Csession_groups$/);
  assert.equal(h.fetchCalls[4].headers['If-None-Match'], '"hm-2"');
}

async function scenarioInsightsOpenedMidRefreshDefersUntilBillCommits() {
  const h = createHarness();
  await h.start();

  // Initial $12.50 bill + calendar committed.
  h.fetchCalls[0].resolveJson(makeBillPayload(), { etag: '"bill-1"' });
  await h.flushMicrotasks();
  h.fetchCalls[1].resolveJson(
    makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }),
    { etag: '"hm-1"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();
  assert.deepEqual(h.odometerCalls.boot, [12.5]);

  // Refresh starts ($19.75 pending); Insights opens mid-refresh.
  h.manualRefresh();
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 3);

  h.openTab(2);
  await h.flushMicrotasks();
  // Must not start comparison against the superseded $12.50 snapshot while refresh is in flight.
  assert.equal(h.fetchCalls.length, 3);

  // Refreshed $19.75 bill arrives -> calendar and comparison are requested against the $19.75 snapshot.
  const refreshedBill = makeBillPayload();
  refreshedBill.summary.cost_cached_usd = 19.75;
  h.fetchCalls[2].resolveJson(refreshedBill, { etag: '"bill-2"' });
  await h.flushMicrotasks();
  h.flushIdle();

  assert.deepEqual(h.odometerCalls.update, [19.75]);
  assert.equal(h.fetchCalls.length, 5);
  const compCall = h.fetchCalls.slice(3).find((c) => !c.url.includes('defer='));
  const hmCall = h.fetchCalls.slice(3).find((c) => /defer=comparison%2Csession_groups$/.test(c.url));
  assert.ok(compCall, 'Expected comparison fetch after refreshed bill commits');
  assert.ok(hmCall, 'Expected calendar fetch after refreshed bill commits');
  assert.equal(hmCall.aborted, false);

  const hmPayload = makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] });
  hmPayload.summary.cost_cached_usd = 19.75;
  hmCall.resolveJson(hmPayload, { etag: '"hm-2"' });
  await h.flushMicrotasks();
  h.flushIdle();

  const fullPayload = makeFullPayload();
  fullPayload.summary.cost_cached_usd = 19.75;
  fullPayload.analytics.comparison.current.cost_cached_usd = 19.75;
  compCall.resolveJson(fullPayload, { etag: '"full-2"' });
  await h.flushMicrotasks();

  assert.deepEqual(h.odometerCalls.update, [19.75]);
  assert.match(h.elements['comparison-content'].innerHTML, /Est\. cost/);
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /heatmap-calendar/);
}

async function scenarioInsightsOpenedMidPoll304StartsComparison() {
  const h = createHarness();
  await h.start();

  h.fetchCalls[0].resolveJson(makeBillPayload(), { etag: '"bill-1"' });
  await h.flushMicrotasks();
  h.fetchCalls[1].resolveJson(
    makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }),
    { etag: '"hm-1"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();

  // Poll starts; Insights opens mid-poll, then poll gets 304.
  await h.firePoll();
  assert.equal(h.fetchCalls.length, 3);
  h.openTab(2);
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 3);

  h.fetchCalls[2].resolve304('"hm-1"');
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 4);
  assert.doesNotMatch(h.fetchCalls[3].url, /defer=/);

  h.fetchCalls[3].resolveJson(makeFullPayload(), { etag: '"full-1"' });
  await h.flushMicrotasks();
  assert.match(h.elements['comparison-content'].innerHTML, /Est\. cost/);
}

async function scenarioStage2HeatmapUpdatesProjectionBeforeSavingEtag() {
  const h = createHarness();
  await h.start();

  h.fetchCalls[0].resolveJson(makeBillPayload(), { etag: '"bill-75"' });
  await h.flushMicrotasks();
  h.flushIdle();
  assert.equal(h.elements['readout-burn'].textContent, '$75.00');
  assert.equal(h.elements['analytics-monthly-projection'].textContent, '$75.00');
  assert.equal(h.elements['card-burn-subtext'].textContent, "Projected from this month's daily average");
  assert.equal(h.elements['analytics-projection-basis'].textContent, 'Current-month daily average × 30');

  // Stage 2 heatmap returns matching bill subset with updated $50 projection, basis, and new ETag.
  const hm50 = makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] });
  hm50.analytics.projected_30d_usd = 50.0;
  hm50.analytics.monthly_projection_usd = 50.0;
  hm50.analytics.projection_basis = '30d_run_rate';
  h.fetchCalls[1].resolveJson(hm50, { etag: '"hm-50"' });
  await h.flushMicrotasks();
  h.flushIdle();

  // Next poll sends the new ETag and gets 304 Not Modified.
  await h.firePoll();
  assert.equal(h.fetchCalls.length, 3);
  assert.equal(h.fetchCalls[2].headers['If-None-Match'], '"hm-50"');
  h.fetchCalls[2].resolve304('"hm-50"');
  await h.flushMicrotasks();

  assert.equal(h.elements['readout-burn'].textContent, '$50.00');
  assert.equal(h.elements['analytics-monthly-projection'].textContent, '$50.00');
  assert.equal(h.elements['card-burn-subtext'].textContent, "Projected from the past 30 days' daily average");
  assert.equal(h.elements['analytics-projection-basis'].textContent, '30-day daily average × 30');
  assert.deepEqual(h.odometerCalls.update, []);
  assert.equal(h.spyCounts.updateCharts, 1);
  assert.equal(h.spyCounts.updateAnalytics, 1);
  assert.equal(h.spyCounts.updateHeatmap, 1);
}

async function scenarioComparisonUpdatesProjectionBeforeSavingEtag() {
  const h = createHarness();
  await h.start();

  h.fetchCalls[0].resolveJson(makeBillPayload(), { etag: '"bill-75"' });
  await h.flushMicrotasks();
  h.fetchCalls[1].resolveJson(
    makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }),
    { etag: '"hm-75"' },
  );
  await h.flushMicrotasks();
  h.flushIdle();
  assert.equal(h.elements['readout-burn'].textContent, '$75.00');
  assert.equal(h.elements['analytics-monthly-projection'].textContent, '$75.00');

  // Open Insights: comparison returns matching bill subset with $50 projection and new ETag.
  h.openTab(2);
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 3);
  const full50 = makeFullPayload();
  full50.analytics.projected_30d_usd = 50.0;
  full50.analytics.monthly_projection_usd = 50.0;
  h.fetchCalls[2].resolveJson(full50, { etag: '"full-50"' });
  await h.flushMicrotasks();

  // Next poll sends the new ETag and gets 304 Not Modified.
  await h.firePoll();
  assert.equal(h.fetchCalls.length, 4);
  assert.equal(h.fetchCalls[3].headers['If-None-Match'], '"full-50"');
  h.fetchCalls[3].resolve304('"full-50"');
  await h.flushMicrotasks();

  assert.equal(h.elements['readout-burn'].textContent, '$50.00');
  assert.equal(h.elements['analytics-monthly-projection'].textContent, '$50.00');
  assert.deepEqual(h.odometerCalls.update, []);
  assert.equal(h.spyCounts.updateCharts, 1);
  assert.equal(h.spyCounts.updateAnalytics, 1);
}

async function scenarioStaleComparisonDroppedAfterPollCommitsNewerBill() {
  const h = createHarness();
  await h.start();

  h.fetchCalls[0].resolveJson(makeBillPayload(), { etag: '"bill-1"' });
  await h.flushMicrotasks();

  // Open Insights: stage-2 heatmap (fetchCalls[1]) and comparison (fetchCalls[2])
  // are both in flight for gen 1, snapshot 1 ($12.50).
  h.openTab(2);
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 3);
  assert.match(h.fetchCalls[1].url, /defer=comparison%2Csession_groups$/);
  assert.doesNotMatch(h.fetchCalls[2].url, /defer=/);

  // Stage-2 heatmap resolves with a newer full payload ($19.75, snapshot 2, same gen 1)
  // via fallback render, with comparison included.
  const baseBill = makeUsagePayload();
  const bill2 = {
    ...makeUsagePayload({
      summary: {
        ...baseBill.summary,
        cost_cached_usd: 19.75,
        total_cost_usd: 19.75,
      },
      analytics: {
        ...baseBill.analytics,
        top_sessions: [{ title: 'Current session data', tool: 'codex', cost_cached_usd: 19.75 }],
        comparison: {
          ...makeComparison(),
          current: { cost_cached_usd: 19.75, total_tokens: 1500, call_count: 5 },
        },
      },
    }),
    ...makeHeatmapFields(),
  };
  h.fetchCalls[1].resolveJson(bill2, { etag: '"bill-2"' });
  await h.flushMicrotasks();
  h.flushIdle();

  assert.deepEqual(h.odometerCalls.update, [19.75]);
  assert.equal(h.fetchCalls[2].aborted, false);

  // Old comparison response ($12.50, gen 1, snapshot 1) resolves last and must be dropped.
  const old = makeFullPayload();
  old.analytics.top_sessions = [{ title: 'Superseded session data', tool: 'codex', cost_cached_usd: 12.5 }];
  h.fetchCalls[2].resolveJson(old, { etag: '"full-1"' });
  await h.flushMicrotasks();

  assert.deepEqual(h.odometerCalls.update, [19.75]);
  assert.match(h.elements['comparison-content'].innerHTML, /Est\. cost/);
  assert.match(h.elements['daily-usage-heatmap'].innerHTML, /heatmap-calendar/);
  assert.match(h.elements['top-sessions-table-body'].innerHTML, /Current session data/);
  assert.doesNotMatch(h.elements['top-sessions-table-body'].innerHTML, /Superseded session data/);
}

async function scenarioFailedRangeRestoresBill() {
  const h = createHarness();
  await h.start();
  h.fetchCalls[0].resolveJson(makeBillPayload());
  await h.flushMicrotasks();
  h.selectRange('7d');
  assert.equal(h.fetchCalls[1].aborted, true);
  h.fetchCalls[2].reject(new Error('offline'));
  await h.flushMicrotasks();
  assert.equal(h.elements['time-range-select'].value, 'month');
  assert.equal(h.toasts.at(-1).type, 'error');
  // The failed switch cancelled the calendar. It must resume for the visible bill.
  assert.match(h.fetchCalls[3].url, /time_range=month/);
  h.fetchCalls[3].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  h.openTab(1);
  assert.match(h.fetchCalls.at(-1).url, /usage\/sessions\?.*time_range=month/);
}

async function scenarioFailedChangesRestoreCustomFilters() {
  const h = createHarness();
  await h.start();
  h.fetchCalls[0].resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  h.selectRange('custom');
  h.elements['custom-start-date'].value = '2026-09-12';
  h.elements['custom-end-date'].value = '2026-09-15';
  h.elements['custom-range-apply'].fire('click');
  h.fetchCalls.at(-1).resolveJson(makeUsagePayload({ time_range: 'custom' }));
  await h.flushMicrotasks();

  h.selectTool(1);
  h.fetchCalls.at(-1).resolveHttpError();
  await h.flushMicrotasks();
  assert.deepEqual(h.radios.map((r) => r.getAttribute('aria-checked')), ['true', 'false', 'false']);
  assert.deepEqual(h.radios.map((r) => r.tabIndex), [0, -1, -1]);
  h.elements['custom-range-edit'].fire('click');
  h.elements['custom-start-date'].value = '2026-09-13';
  h.elements['custom-range-apply'].fire('click');
  h.fetchCalls.at(-1).resolveHttpError();
  await h.flushMicrotasks();
  h.selectRange('24h');
  h.fetchCalls.at(-1).resolveHttpError();
  await h.flushMicrotasks();
  assert.equal(h.elements['time-range-select'].value, 'custom');
  assert.equal(h.elements['custom-range-edit'].hidden, false);
  h.manualRefresh();
  const params = new URL(h.fetchCalls.at(-1).url, 'http://localhost').searchParams;
  assert.deepEqual(['tool', 'time_range', 'start', 'end'].map((key) => params.get(key)),
    ['all', 'custom', '2026-09-12', '2026-09-15']);
}


function makeLandingBill() {
  const payload = makeUsagePayload();
  const modelName = 'claude-haiku-4-5';
  const key = `claude|${modelName}`;
  const model = { ...payload.models[0], key, model: modelName, provider: 'claude', tool: 'claude-code' };
  return {
    ...makeBillView(),
    landing: {
      models: [model],
      timeline: payload.timeline,
      timeline_by_model: { [key]: [{ total_tokens: 1500, cached_input: 300 }] },
      model_index: { [key]: { model: modelName, tool: 'claude-code' } },
    },
  };
}

async function startLanding(options = {}) {
  const h = createHarness({ useBillView: true, realLanding: true, ...options });
  await h.start();
  const initial = makeLandingBill();
  h.fetchCalls[0].resolveJson(initial);
  await h.flushMicrotasks();
  assert.equal(h.lines.children.length, 1, 'receipt visible together with meter');
  assert.ok(h.lines.children[0].title.includes(initial.landing.models[0].model));
  assert.ok(!h.lines.children[0].classList.contains('receipt__line--pending'));
  assert.deepEqual(h.odometerCalls.immediate, [12.5]);
  assert.equal(h.elements['readout-haiku'].textContent, '100.0%');
  for (const name of ['haiku', 'tokens', 'calls', 'burn']) {
    assert.match(h.elements[`sparkline-${name}`].innerHTML, /<svg/);
  }
  assert.equal(h.fetchCalls.length, 1, 'no eager secondary request');
  assert.equal(h.spyCounts.updateCharts, 0);
  assert.equal(h.hasDelay(), true);
  return h;
}

async function interactBeforeBill(action) {
  const h = createHarness({ useBillView: true, realLanding: true });
  await h.start();
  action(h);
  assert.equal(h.fetchCalls.length, 1, 'the initial bill keeps priority');
  h.fetchCalls[0].resolveJson(makeLandingBill());
  await h.flushMicrotasks();
  assert.equal(h.hasDelay(), false, 'the user already asked for details');
  const details = () => h.fetchCalls.filter((call) => /defer=comparison%2Csession_groups/.test(call.url));
  assert.equal(details().length, 1);
  h.scroll();
  await h.flushMicrotasks();
  assert.equal(details().length, 1, 'only one detail request');
  return h;
}

async function scenarioLandingFirst() {
  let h = await startLanding();
  await h.fireTimer((timer) => timer.delay === 500);
  assert.equal(h.fetchCalls.length, 2);
  assert.match(h.fetchCalls[1].url, /view=summary/);
  assert.equal(h.elements['readout-haiku'].textContent, '100.0%');

  h = await startLanding();
  h.scroll();
  await h.flushMicrotasks();
  assert.equal(h.fetchCalls.length, 2, 'scroll promotes the detail load immediately');
  assert.equal(h.hasDelay(), false);

  h = await startLanding();
  h.selectRange('7d');
  await h.flushMicrotasks();
  assert.equal(h.hasDelay(), false, 'filter invalidates the pending startup delay');
  assert.equal(h.fetchCalls.length, 2);
  assert.match(h.fetchCalls[1].url, /time_range=7d/);

  h = await startLanding();
  h.openTab(1);
  await h.flushMicrotasks();
  assert.match(h.fetchCalls[1].url, /usage\/sessions/);

  h = await startLanding({ lazy: true });
  assert.equal(h.lazyScripts.length, 0, 'visualization scripts wait for the landing view');
  await h.fireTimer((timer) => timer.delay === 500);
  assert.deepEqual(h.lazyScripts.map((script) => script.src), [
    '/static/js/charts.js?v=1', '/static/js/skyline.js?v=2',
  ]);
  assert.equal(h.fetchCalls.length, 2, 'details start while scripts load');
  h.fetchCalls[1].resolveJson(makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }));
  await h.flushMicrotasks();
  assert.equal(h.spyCounts.updateCharts, 0, 'render waits for visualization scripts');
  h.lazyScripts.forEach((script) => script.onload());
  await h.flushMicrotasks();
  assert.equal(h.spyCounts.updateCharts, 1);
  assert.ok(h.placeholders.every((placeholder) => placeholder.removed));

  h = await startLanding({ lazy: true });
  await h.fireTimer((timer) => timer.delay === 500);
  h.fetchCalls[1].resolveJson(makeBillPayload({ ...makeHeatmapFields(), deferred: ['comparison', 'session_groups'] }));
  h.lazyScripts[0].onerror();
  h.lazyScripts[1].onload();
  await h.flushMicrotasks();
  assert.equal(h.spyCounts.updateCharts, 1, 'available views still render after a script load failure');
  assert.equal(h.placeholders[0].removed, false);
  h.selectRange('7d');
  await h.flushMicrotasks();
  h.fetchCalls.at(-1).resolveJson(makeUsagePayload());
  await h.flushMicrotasks();
  assert.equal(h.lazyScripts.length, 3, 'the next request retries the failed script');
  h.lazyScripts[2].onload();
  await h.flushMicrotasks();
  assert.ok(h.placeholders.every((placeholder) => placeholder.removed));

  h = await startLanding({ withoutCharts: true });
  const models = [
    { model: 'Claude Haiku 4.5', total_tokens: 130, cached_input: 20 },
    { model: 'Claude Sonnet 4', total_tokens: 70, cached_input: 40 },
  ];
  h.window.DashboardAllocationTargets.render({ models });
  assert.equal(h.elements['readout-haiku'].textContent, '65.0%');
  h.basisButtons[1].closest = () => h.basisButtons[1];
  h.elements['haiku-basis'].contains = (node) => h.basisButtons.includes(node);
  h.elements['haiku-basis'].fire('click', { target: h.basisButtons[1] });
  assert.equal(h.elements['readout-haiku'].textContent, '78.6%', 'cache toggle works before chart scripts load');

  h = createHarness({
    useBillView: true, realLanding: true, withoutCharts: true,
    stored: {
      'aiud.haikuShareCache': 'exclude',
      'aiud.allocationTarget': JSON.stringify({
        preset: 'custom', models: ['Claude Sonnet 4'], minPct: 20, maxPct: 40,
      }),
    },
  });
  await h.start();
  h.fetchCalls[0].resolveJson({
    ...makeBillView(),
    landing: { models, timeline: [], timeline_by_model: {}, model_index: {} },
  });
  await h.flushMicrotasks();
  assert.equal(h.elements['readout-haiku'].textContent, '21.4%', 'saved allocation and cache basis apply on landing');
}


const scenarios = {
  scrollBeforeBill: () => interactBeforeBill((h) => h.scroll()),
  insightsBeforeBill: async () => {
    const h = await interactBeforeBill((h) => h.openTab(2));
    assert.ok(h.fetchCalls.some((call) => /view=summary/.test(call.url) && !/defer=/.test(call.url)));
  },
  landingFirst: scenarioLandingFirst,
  failedRangeRestoresBill: scenarioFailedRangeRestoresBill,
  failedChangesRestoreCustomFilters: scenarioFailedChangesRestoreCustomFilters,
  billInsightsPricingCloseOnly: scenarioBillInsightsPricingCloseOnly,
  billInsightsPricingAfterClose: scenarioBillInsightsPricingAfterClose,
  billInsightsDetailsFirst: scenarioBillInsightsDetailsFirst,
  billInsightsPending: scenarioBillInsightsPending,
  billInsightsAfterDetailsFailure: scenarioBillInsightsAfterDetailsFailure,
  billSessionsBeforeBill: scenarioBillSessionsBeforeBill,
  deferredSessionGroupsArriveWithComparison: scenarioDeferredSessionGroupsArriveWithComparison,
  fullCalendarResponseIncludesSessionGroups: scenarioFullCalendarResponseIncludesSessionGroups,
  olderStagedServerRetriesUsingLegacyDefer: scenarioOlderStagedServerRetriesUsingLegacyDefer,
  legacyRetryDropsConditionalValidator: scenarioLegacyRetryDropsConditionalValidator,
  unrelatedBadRequestIsNotRetried: scenarioUnrelatedBadRequestIsNotRetried,
  billThenStage2: scenarioBillThenStage2,
  initialBillThenDetails: scenarioInitialBillThenDetails,
  initialBillDetailsFailure: scenarioInitialBillDetailsFailure,
  initialBillDetailsSuperseded: scenarioInitialBillDetailsSuperseded,
  initialBillDisabledOrUnsupported: scenarioInitialBillDisabledOrUnsupported,
  initialBillFailureStopsLoading: scenarioInitialBillFailureStopsLoading,
  initialBillSupersededStopsLoading: scenarioInitialBillSupersededStopsLoading,
  insightsGroupedSessions: scenarioInsightsGroupedSessions,
  filterChangeDiscardsStage2: scenarioFilterChangeDiscardsStage2,
  mismatchedSubsetFullRender: scenarioMismatchedSubsetFullRender,
  oldServerSingleRender: scenarioOldServerSingleRender,
  stage2FailureAndPollRetry: scenarioStage2FailureAndPollRetry,
  insightsBeforeStage2OrderA: scenarioInsightsBeforeStage2OrderA,
  insightsBeforeStage2OrderB: scenarioInsightsBeforeStage2OrderB,
  insightsFailureAndNonMonth: scenarioInsightsFailureAndNonMonth,
  stage2StaleGenerationDiscarded: scenarioStage2StaleGenerationDiscarded,
  pendingRenderStage2UsesProducingGeneration: scenarioPendingRenderStage2UsesProducingGeneration,
  poll304DuringInsightsComparison: scenarioPoll304DuringInsightsComparison,
  pendingRenderReactivationWithInsightsOpen: scenarioPendingRenderReactivationWithInsightsOpen,
  poll304DuringPendingRenderStage2Heatmap: scenarioPoll304DuringPendingRenderStage2Heatmap,
  fullResponseRefreshesAppliedHeatmap: scenarioFullResponseRefreshesAppliedHeatmap,
  fullResponseUnchangedHeatmapNoRerender: scenarioFullResponseUnchangedHeatmapNoRerender,
  failedPollRelaunchesComparison500: scenarioFailedPollRelaunchesComparison500,
  failedPollRelaunchesComparisonNetwork: scenarioFailedPollRelaunchesComparisonNetwork,
  failedPollRelaunchesComparisonRefreshOff: scenarioFailedPollRelaunchesComparisonRefreshOff,
  failedPollRelaunchesComparisonStaleFirst: scenarioFailedPollRelaunchesComparisonStaleFirst,
  failedManualRefreshRelaunchesStage2: scenarioFailedManualRefreshRelaunchesStage2,
  projectionDriftNoRerender: scenarioProjectionDriftNoRerender,
  projectionDriftWithUsageChangeRerender: scenarioProjectionDriftWithUsageChangeRerender,
  pendingCalendarDoesNotBlockRefresh: scenarioPendingCalendarDoesNotBlockRefresh,
  calendarTimeoutRetryAndError: scenarioCalendarTimeoutRetryAndError,
  pollAfterClosingInsightsDefersComparison: scenarioPollAfterClosingInsightsDefersComparison,
  pollAfterClosingInsightsRequiresFreshOnFormatSwitch: scenarioPollAfterClosingInsightsRequiresFreshOnFormatSwitch,
  insightsOpenedMidRefreshDefersUntilBillCommits: scenarioInsightsOpenedMidRefreshDefersUntilBillCommits,
  insightsOpenedMidPoll304StartsComparison: scenarioInsightsOpenedMidPoll304StartsComparison,
  stage2HeatmapUpdatesProjectionBeforeSavingEtag: scenarioStage2HeatmapUpdatesProjectionBeforeSavingEtag,
  comparisonUpdatesProjectionBeforeSavingEtag: scenarioComparisonUpdatesProjectionBeforeSavingEtag,
  staleComparisonDroppedAfterPollCommitsNewerBill: scenarioStaleComparisonDroppedAfterPollCommitsNewerBill,
};

scenarios[scenario]().then(
  () => process.stdout.write(JSON.stringify({ ok: true })),
  (err) => {
    console.error(err && err.stack ? err.stack : String(err));
    process.exit(1);
  },
);
"""


@pytest.mark.parametrize(
    "scenario",
    [
        "scrollBeforeBill",
        "insightsBeforeBill",
        "landingFirst",
        "failedRangeRestoresBill",
        "failedChangesRestoreCustomFilters",
        "billInsightsPricingCloseOnly",
        "billInsightsPricingAfterClose",
        "billInsightsDetailsFirst",
        "billInsightsPending",
        "billInsightsAfterDetailsFailure",
        "billSessionsBeforeBill",
        "deferredSessionGroupsArriveWithComparison",
        "fullCalendarResponseIncludesSessionGroups",
        "olderStagedServerRetriesUsingLegacyDefer",
        "legacyRetryDropsConditionalValidator",
        "unrelatedBadRequestIsNotRetried",
        "billThenStage2",
        "initialBillThenDetails",
        "initialBillDetailsFailure",
        "initialBillDetailsSuperseded",
        "initialBillDisabledOrUnsupported",
        "initialBillFailureStopsLoading",
        "initialBillSupersededStopsLoading",
        "insightsGroupedSessions",
        "filterChangeDiscardsStage2",
        "mismatchedSubsetFullRender",
        "oldServerSingleRender",
        "stage2FailureAndPollRetry",
        "insightsBeforeStage2OrderA",
        "insightsBeforeStage2OrderB",
        "insightsFailureAndNonMonth",
        "stage2StaleGenerationDiscarded",
        "pendingRenderStage2UsesProducingGeneration",
        "poll304DuringInsightsComparison",
        "pendingRenderReactivationWithInsightsOpen",
        "poll304DuringPendingRenderStage2Heatmap",
        "fullResponseRefreshesAppliedHeatmap",
        "fullResponseUnchangedHeatmapNoRerender",
        "failedPollRelaunchesComparison500",
        "failedPollRelaunchesComparisonNetwork",
        "failedPollRelaunchesComparisonRefreshOff",
        "failedPollRelaunchesComparisonStaleFirst",
        "failedManualRefreshRelaunchesStage2",
        "projectionDriftNoRerender",
        "projectionDriftWithUsageChangeRerender",
        "pendingCalendarDoesNotBlockRefresh",
        "calendarTimeoutRetryAndError",
        "pollAfterClosingInsightsDefersComparison",
        "pollAfterClosingInsightsRequiresFreshOnFormatSwitch",
        "insightsOpenedMidRefreshDefersUntilBillCommits",
        "insightsOpenedMidPoll304StartsComparison",
        "stage2HeatmapUpdatesProjectionBeforeSavingEtag",
        "comparisonUpdatesProjectionBeforeSavingEtag",
        "staleComparisonDroppedAfterPollCommitsNewerBill",
    ],
)
def test_staged_loading_scenario(scenario: str) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the staged loading harness")

    js_dir = Path(__file__).resolve().parents[1] / "src" / "static" / "js"
    result = subprocess.run(
        [node, "-e", NODE_STAGED_HARNESS, str(js_dir), scenario],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"ok": True}


def test_insights_averages_show_placeholders_before_usage_loads() -> None:
    template = Path(__file__).resolve().parents[1] / "src" / "templates" / "index.html"
    html = template.read_text(encoding="utf-8")
    for field in ("analytics-avg-cost", "analytics-avg-tokens"):
        average = re.search(rf'<dd\b[^>]*\bid="{field}"[^>]*>([^<]*)</dd>', html)
        assert average is not None
        assert average.group(1).strip() == "–"


def test_large_visualizations_are_deferred_and_versioned() -> None:
    from src.app import version_static_assets

    root = Path(__file__).resolve().parents[1]
    html = version_static_assets((root / "src/templates/index.html").read_text(encoding="utf-8"))
    scripts = []

    class ScriptParser(HTMLParser):
        def handle_starttag(self, tag, attrs):
            if tag == "script":
                scripts.append(dict(attrs))

    ScriptParser().feed(html)
    for name in ("charts.js", "skyline.js"):
        lazy = [script for script in scripts if name in script.get("data-src", "")]
        assert len(lazy) == 1
        assert lazy[0]["type"] == "application/x-dashboard-lazy"
        assert "?v=" in lazy[0]["data-src"]
        assert not any(name in script.get("src", "") for script in scripts)
