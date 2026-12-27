"""Tests for user-configurable model allocation targets."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INDEX_HTML = ROOT / "src" / "templates" / "index.html"
JS_DIR = ROOT / "src" / "static" / "js"


NODE_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const [jsDir, scenario] = process.argv.slice(1);

function createElement(tagName = 'div', fields = {}, htmlWrites = null) {
  const handlers = {};
  const attributes = {};
  const classes = new Set();
  const children = [];
  let _innerHTML = '';
  let _textContent = '';

  const el = {
    tagName: String(tagName).toUpperCase(),
    dataset: {},
    style: {},
    children,
    hidden: false,
    disabled: false,
    checked: false,
    value: '',
    type: '',
    isConnected: true,
    classList: {
      add(...names) { names.forEach((n) => classes.add(n)); },
      remove(...names) { names.forEach((n) => classes.delete(n)); },
      contains(name) { return classes.has(name); },
      toggle(name, force) {
        const add = force === undefined ? !classes.has(name) : Boolean(force);
        if (add) classes.add(name); else classes.delete(name);
        return add;
      },
    },
    get innerHTML() { return _innerHTML; },
    set innerHTML(val) {
      const str = String(val);
      _innerHTML = str;
      if (str === '') {
        children.length = 0;
      } else if (htmlWrites) {
        htmlWrites.push({ tag: el.tagName, id: el.id || '', value: str });
      }
    },
    insertAdjacentHTML(_position, val) {
      if (htmlWrites) {
        htmlWrites.push({ tag: el.tagName, id: el.id || '', value: String(val) });
      }
    },
    get textContent() { return _textContent; },
    set textContent(val) {
      _textContent = String(val);
    },
    appendChild(child) {
      children.push(child);
      child.parentElement = el;
      return child;
    },
    replaceChildren(...nodes) {
      children.length = 0;
      nodes.forEach((n) => el.appendChild(n));
    },
    querySelector(selector) {
      if (selector.startsWith('#')) {
        const id = selector.slice(1);
        for (const c of children) {
          if (c.id === id) return c;
          const found = c.querySelector && c.querySelector(selector);
          if (found) return found;
        }
      }
      return null;
    },
    querySelectorAll(selector) {
      const results = [];
      const walk = (node) => {
        for (const c of node.children || []) {
          if (selector === 'input[type="checkbox"]' && c.tagName === 'INPUT' && c.type === 'checkbox') {
            results.push(c);
          } else if (selector === 'input[type="checkbox"]:checked' && c.tagName === 'INPUT' && c.type === 'checkbox' && c.checked) {
            results.push(c);
          }
          walk(c);
        }
      };
      walk(el);
      return results;
    },
    contains(node) {
      if (node === el) return true;
      return children.some((c) => c === node || (c.contains && c.contains(node)));
    },
    closest() { return null; },
    hasAttribute(name) { return name in attributes; },
    getAttribute(name) { return attributes[name]; },
    setAttribute(name, value) { attributes[name] = String(value); },
    removeAttribute(name) { delete attributes[name]; },
    addEventListener(type, fn) { (handlers[type] ||= []).push(fn); },
    fire(type, event = {}) {
      const evt = {
        target: el,
        currentTarget: el,
        defaultPrevented: false,
        preventDefault() { this.defaultPrevented = true; },
        stopPropagation() {},
        ...event,
      };
      for (const fn of handlers[type] || []) fn(evt);
      return evt;
    },
    focus() { el.focused = true; },
    getBoundingClientRect() { return { top: 0, left: 0, bottom: 100, right: 100, width: 100, height: 28 }; },
    ...fields,
  };
  return el;
}

function createHarness({ storedRaw, brokenStorage = false, basis = 'include', loadDashboard = false, fetchImpl = null, deferCharts = false } = {}) {
  const stored = new Map();
  if (storedRaw !== undefined) stored.set('aiud.allocationTarget', storedRaw);
  if (basis !== undefined) stored.set('aiud.haikuShareCache', basis);

  const htmlWrites = [];
  const docListeners = {};
  const mounts = {};
  const body = createElement('body', {}, htmlWrites);
  const basisButtons = ['include', 'exclude'].map((b) => createElement('button', {
    dataset: { basis: b },
    closest() { return this; },
    focus() { this.focused = true; },
  }, htmlWrites));
  const toolRadios = ['all', 'claude-code', 'codex'].map((tool, index) => {
    const radio = createElement('button', {
      id: `tool-radio-${tool}`,
      tabIndex: index === 0 ? 0 : -1,
    }, htmlWrites);
    radio.setAttribute('role', 'radio');
    radio.setAttribute('data-tool', tool);
    radio.setAttribute('aria-checked', index === 0 ? 'true' : 'false');
    return radio;
  });

  for (const id of [
    'haiku-row',
    'card-haiku-label',
    'card-haiku-subtext',
    'haiku-breakdown',
    'sparkline-haiku',
    'sparkline-burn',
    'allocation-model-list',
    'allocation-target-error',
  ]) {
    mounts[id] = createElement('div', { id }, htmlWrites);
  }
  mounts['readout-haiku'] = createElement('span', {
    id: 'readout-haiku',
    closest: () => mounts['haiku-row'],
  }, htmlWrites);
  mounts['haiku-basis'] = createElement('span', {
    id: 'haiku-basis',
    querySelectorAll: () => basisButtons,
    contains: (node) => basisButtons.includes(node),
  }, htmlWrites);
  mounts['tool-filter'] = createElement('div', {
    id: 'tool-filter',
    querySelectorAll: (sel) => (sel === '[role="radio"]' ? toolRadios : []),
  }, htmlWrites);
  mounts['time-range-select'] = createElement('select', {
    id: 'time-range-select',
    value: '30d',
    options: [],
  }, htmlWrites);
  mounts['allocation-target-toggle'] = createElement('button', { id: 'allocation-target-toggle' }, htmlWrites);
  mounts['allocation-target-toggle'].setAttribute('aria-expanded', 'false');
  mounts['allocation-target-panel'] = createElement('div', { id: 'allocation-target-panel', hidden: true }, htmlWrites);
  mounts['allocation-target-form'] = createElement('form', { id: 'allocation-target-form' }, htmlWrites);
  mounts['allocation-min-input'] = createElement('input', { id: 'allocation-min-input', type: 'number', value: '60' }, htmlWrites);
  mounts['allocation-max-input'] = createElement('input', { id: 'allocation-max-input', type: 'number', value: '70' }, htmlWrites);
  mounts['allocation-target-reset'] = createElement('button', { id: 'allocation-target-reset', type: 'button' }, htmlWrites);
  mounts['allocation-target-cancel'] = createElement('button', { id: 'allocation-target-cancel', type: 'button' }, htmlWrites);

  class Chart {
    static defaults = {
      font: {}, plugins: { legend: {}, tooltip: {} }, elements: { line: {} },
      transitions: { active: { animation: {} } }, animation: {},
    };
    static getChart() {}
    constructor(canvas, config) { this.canvas = canvas; this.config = config; }
    stop() {}
    update() {}
  }

  const localStorage = brokenStorage
    ? {
        getItem() { throw new Error('storage disabled'); },
        setItem() { throw new Error('storage disabled'); },
        removeItem() { throw new Error('storage disabled'); },
      }
    : {
        getItem(k) { return stored.has(k) ? stored.get(k) : null; },
        setItem(k, v) { stored.set(k, String(v)); },
        removeItem(k) { stored.delete(k); },
      };

  const window = {
    innerWidth: 1200,
    innerHeight: 800,
    console,
    localStorage,
    matchMedia() { return { matches: true, addEventListener() {}, addListener() {} }; },
    addEventListener() {},
    requestIdleCallback(cb) { cb(); },
    requestAnimationFrame(cb) { cb(); return 1; },
    cancelAnimationFrame() {},
    setTimeout: () => 1,
    clearTimeout() {},
    PageActivity: { isActive: () => true, onChange: () => () => {} },
    DashboardAnalytics: { updateAnalytics() {}, updateComparison() {} },
    DashboardTables: { renderModelLedger() {}, renderModelTable() {}, renderSessionsTable() {} },
  };

  const document = {
    readyState: loadDashboard ? 'loading' : 'complete',
    documentElement: { getAttribute() { return null; }, setAttribute() {} },
    activeElement: body,
    body,
    addEventListener(type, fn) { (docListeners[type] ||= []).push(fn); },
    dispatchEvent() {},
    querySelectorAll() { return []; },
    getElementById: (id) => mounts[id] || null,
    createElement: (tag) => createElement(tag, {}, htmlWrites),
  };

  const context = vm.createContext({
    window,
    document,
    Chart,
    Promise,
    URLSearchParams,
    Intl,
    Date,
    AbortController,
    fetch: fetchImpl,
    console: { error(...args) { throw new Error(args.join(' ')); } },
    getComputedStyle() { return { getPropertyValue() { return '#fff'; } }; },
  });

  function loadScript(name) {
    vm.runInContext(fs.readFileSync(`${jsDir}/${name}.js`, 'utf8'), context, { filename: `${name}.js` });
  }
  loadScript('utils');
  if (loadDashboard) loadScript('api');
  loadScript('sparklines');
  loadScript('allocation-targets');
  if (!deferCharts) loadScript('charts');
  if (loadDashboard) loadScript('dashboard');

  async function flushMicrotasks() {
    for (let i = 0; i < 4; i += 1) {
      await new Promise((resolve) => setImmediate(resolve));
    }
  }

  return {
    window,
    loadCharts: () => loadScript('charts'),
    mounts,
    stored,
    basisButtons,
    toolRadios,
    htmlWrites,
    flushMicrotasks,
    async startDashboard() {
      for (const fn of (docListeners.DOMContentLoaded || [])) fn();
      await flushMicrotasks();
    },
  };
}

function samplePayload() {
  return {
    timeline: [{ date: '2026-09-01' }, { date: '2026-09-02' }],
    model_index: {
      h: { model: 'Claude Haiku 4.5' },
      s: { model: 'Claude Sonnet 4' },
      g: { model: 'gpt-5' },
    },
    timeline_by_model: {
      h: [{ total_tokens: 60, cached_input: 10 }, { total_tokens: 70, cached_input: 10 }],
      s: [{ total_tokens: 40, cached_input: 20 }, { total_tokens: 30, cached_input: 20 }],
      g: [{ total_tokens: 100, cached_input: 0 }, { total_tokens: 100, cached_input: 0 }],
    },
    models: [
      { model: 'Claude Haiku 4.5', total_tokens: 130, cached_input: 20 },
      { model: 'Claude Sonnet 4', total_tokens: 70, cached_input: 40 },
      { model: 'gpt-5', total_tokens: 200, cached_input: 0 },
    ],
  };
}

const scenarios = {
  basisWhileLoadingDetails() {
    const h = createHarness({ deferCharts: true });
    h.window.DashboardSparklines.update(samplePayload());
    assert.equal(h.mounts['readout-haiku'].textContent, '65.0%');
    h.loadCharts();
    h.mounts['haiku-basis'].fire('click', { target: h.basisButtons[1] });
    assert.equal(h.mounts['readout-haiku'].textContent, '78.6%');
    assert.match(h.mounts['sparkline-haiku'].innerHTML, /<svg/);
    assert.equal(h.stored.get('aiud.haikuShareCache'), 'exclude');
    h.window.DashboardCharts.updateCharts(samplePayload(), { tool: 'all' });
    assert.equal(h.mounts['readout-haiku'].textContent, '78.6%');
    h.mounts['haiku-basis'].fire('keydown', { target: h.basisButtons[1], key: 'ArrowLeft' });
    assert.equal(h.mounts['readout-haiku'].textContent, '65.0%');
    assert.equal(h.basisButtons[0].getAttribute('aria-checked'), 'true');
  },

  editingAcrossDetails() {
    const h = createHarness({ deferCharts: true });
    h.window.DashboardSparklines.update(samplePayload());
    h.mounts['allocation-target-toggle'].fire('click');
    const boxes = () => h.mounts['allocation-model-list'].querySelectorAll('input[type="checkbox"]');
    const sonnet = boxes().find((box) => box.value === 'Claude Sonnet 4');
    sonnet.checked = true;
    h.mounts['allocation-min-input'].value = '20';
    h.mounts['allocation-max-input'].value = '40';
    h.loadCharts();
    h.window.DashboardCharts.updateCharts(samplePayload(), { tool: 'all' });
    assert.equal(boxes().find((box) => box.value === sonnet.value).checked, true);
    assert.equal(h.stored.has('aiud.allocationTarget'), false);
    h.mounts['allocation-target-form'].fire('submit');
    assert.deepEqual(JSON.parse(h.stored.get('aiud.allocationTarget')), {
      preset: 'custom', models: ['Claude Sonnet 4'], minPct: 20, maxPct: 40,
    });
    assert.equal(h.mounts['readout-haiku'].textContent, '35.0%');
  },

  defaultHaiku() {
    const h = createHarness();
    const draws = () => h.htmlWrites.filter((w) => w.id === 'sparkline-haiku').length;
    h.window.DashboardCharts.updateCharts(samplePayload(), { tool: 'all' });
    assert.equal(draws(), 1, 'update should draw the allocation card once');
    assert.equal(h.mounts['card-haiku-label'].textContent, 'Haiku share');
    assert.equal(h.mounts['readout-haiku'].textContent, '65.0%');
    assert.equal(h.mounts['card-haiku-subtext'].textContent, 'Of all Claude tokens, within the 60–70% target');
    assert.match(h.mounts['sparkline-haiku'].innerHTML, /class="spark-band" y="9\.80".* height="2\.10"/);

    // Cache toggle still works with default Haiku target: (130-20) / ((130-20)+(70-40)) = 110 / 140 = 78.6%
    const before = draws();
    h.mounts['haiku-basis'].fire('click', { target: h.basisButtons[1] });
    assert.equal(draws() - before, 1, 'basis click should draw the allocation card once');
    assert.equal(h.mounts['readout-haiku'].textContent, '78.6%');
    assert.equal(h.mounts['card-haiku-subtext'].textContent, 'Of Claude tokens without cache reads, above the 60–70% target');
  },

  customModelAndBand() {
    const h = createHarness();
    const payload = samplePayload();
    payload.models.push({ model: '<img src=x onerror=alert(1)>', total_tokens: 100, cached_input: 0 });
    h.window.DashboardCharts.updateCharts(payload, { tool: 'all' });

    // Select Claude Sonnet 4 with 20-40% target (70 / 200 Claude = 35.0%, within)
    const checkboxes = h.mounts['allocation-model-list'].querySelectorAll('input[type="checkbox"]');
    const sonnetBox = checkboxes.find((cb) => cb.value === 'Claude Sonnet 4');
    assert.ok(sonnetBox, 'Sonnet checkbox should be rendered');
    sonnetBox.checked = true;
    h.mounts['allocation-min-input'].value = '20';
    h.mounts['allocation-max-input'].value = '40';
    h.mounts['allocation-target-form'].fire('submit');

    assert.equal(h.mounts['readout-haiku'].textContent, '35.0%');
    assert.equal(h.mounts['card-haiku-label'].textContent, 'Claude Sonnet 4 share');
    assert.equal(h.mounts['card-haiku-subtext'].textContent, 'Of all Claude tokens, within the 20–40% target');

    // Select non-Claude model (gpt-5): 200 / 500 total tokens = 40.0%
    let updatedBoxes = h.mounts['allocation-model-list'].querySelectorAll('input[type="checkbox"]');
    updatedBoxes.forEach((cb) => { cb.checked = cb.value === 'gpt-5'; });
    h.mounts['allocation-min-input'].value = '50';
    h.mounts['allocation-max-input'].value = '80';
    h.mounts['allocation-target-form'].fire('submit');
    assert.equal(h.mounts['readout-haiku'].textContent, '40.0%');
    assert.equal(h.mounts['card-haiku-subtext'].textContent, 'Of all tokens, below the 50–80% target');

    // Safe rendering: malicious model name is never injected as raw HTML
    const maliciousName = '<img src=x onerror=alert(1)>';
    updatedBoxes = h.mounts['allocation-model-list'].querySelectorAll('input[type="checkbox"]');
    const maliciousBox = updatedBoxes.find((cb) => cb.value === maliciousName);
    assert.ok(maliciousBox);
    const maliciousSpan = maliciousBox.parentElement.children.find((c) => c.tagName === 'SPAN');
    assert.equal(maliciousSpan.textContent, maliciousName);
    assert.equal(
      h.htmlWrites.some((w) => w.value.includes('<img') || w.value.includes('onerror=')),
      false,
      'Malicious model name must never be written via innerHTML',
    );
    assert.deepEqual(
      h.htmlWrites.filter((w) => w.id !== 'sparkline-haiku'),
      [],
      'Only sparkline-haiku should write SVG via innerHTML',
    );
    updatedBoxes.forEach((cb) => { cb.checked = cb.value === maliciousName; });
    h.mounts['allocation-target-form'].fire('submit');
    assert.equal(h.mounts['card-haiku-label'].textContent, `${maliciousName} share`);
    assert.equal(
      h.htmlWrites.some((w) => w.id === 'card-haiku-label' || w.value.includes('<img') || w.value.includes('onerror=')),
      false,
      'Selected malicious model name must not be written via innerHTML',
    );
  },

  persistence() {
    const h1 = createHarness();
    h1.window.DashboardCharts.updateCharts(samplePayload(), { tool: 'all' });
    const checkboxes = h1.mounts['allocation-model-list'].querySelectorAll('input[type="checkbox"]');
    checkboxes.find((cb) => cb.value === 'Claude Sonnet 4').checked = true;
    h1.mounts['allocation-min-input'].value = '25';
    h1.mounts['allocation-max-input'].value = '45';
    h1.mounts['allocation-target-form'].fire('submit');

    const saved = h1.stored.get('aiud.allocationTarget');
    assert.ok(saved, 'Target should be persisted in localStorage');

    const h2 = createHarness({ storedRaw: saved });
    h2.window.DashboardCharts.updateCharts(samplePayload(), { tool: 'all' });
    assert.equal(h2.mounts['readout-haiku'].textContent, '35.0%');
    assert.equal(h2.mounts['card-haiku-label'].textContent, 'Claude Sonnet 4 share');
    assert.equal(h2.mounts['card-haiku-subtext'].textContent, 'Of all Claude tokens, within the 25–45% target');
  },

  resetTarget() {
    const saved = JSON.stringify({ preset: 'custom', models: ['Claude Sonnet 4'], minPct: 10, maxPct: 20 });
    const h = createHarness({ storedRaw: saved });
    h.window.DashboardCharts.updateCharts(samplePayload(), { tool: 'all' });
    assert.equal(h.mounts['readout-haiku'].textContent, '35.0%');

    h.mounts['allocation-target-reset'].fire('click');
    assert.equal(h.mounts['card-haiku-label'].textContent, 'Haiku share');
    assert.equal(h.mounts['readout-haiku'].textContent, '65.0%');
    assert.equal(h.mounts['card-haiku-subtext'].textContent, 'Of all Claude tokens, within the 60–70% target');
    assert.equal(h.mounts['allocation-min-input'].value, '60');
    assert.equal(h.mounts['allocation-max-input'].value, '70');
    const parsed = JSON.parse(h.stored.get('aiud.allocationTarget'));
    assert.equal(parsed.preset, 'haiku');
    assert.deepEqual(parsed.models, []);
  },

  invalidData() {
    // 1. Corrupt JSON in storage falls back to Haiku 60-70%
    const h1 = createHarness({ storedRaw: '{not-valid-json' });
    h1.window.DashboardCharts.updateCharts(samplePayload(), { tool: 'all' });
    assert.equal(h1.mounts['readout-haiku'].textContent, '65.0%');

    // 2. Inverted / out-of-range stored values fall back to Haiku 60-70%
    const h2 = createHarness({ storedRaw: JSON.stringify({ preset: 'custom', models: ['gpt-5'], minPct: 90, maxPct: 10 }) });
    h2.window.DashboardCharts.updateCharts(samplePayload(), { tool: 'all' });
    assert.equal(h2.mounts['card-haiku-label'].textContent, 'Haiku share');
    assert.equal(h2.mounts['readout-haiku'].textContent, '65.0%');

    // 3. Throwing localStorage does not crash
    const h3 = createHarness({ brokenStorage: true });
    h3.window.DashboardCharts.updateCharts(samplePayload(), { tool: 'all' });
    assert.equal(h3.mounts['readout-haiku'].textContent, '65.0%');

    // 4. Form validation rejects min > max and out-of-range values without overwriting valid target
    h1.mounts['allocation-min-input'].value = '80';
    h1.mounts['allocation-max-input'].value = '20';
    h1.mounts['allocation-target-form'].fire('submit');
    assert.equal(h1.mounts['allocation-target-error'].hidden, false);
    assert.ok(h1.mounts['allocation-target-error'].textContent.length > 0);
    assert.equal(h1.mounts['readout-haiku'].textContent, '65.0%');

    h1.mounts['allocation-min-input'].value = '-5';
    h1.mounts['allocation-max-input'].value = '120';
    h1.mounts['allocation-target-form'].fire('submit');
    assert.equal(h1.mounts['allocation-target-error'].hidden, false);
  },

  blankPercentages() {
    const h = createHarness({ storedRaw: JSON.stringify({ preset: 'haiku', models: [], minPct: 60, maxPct: 70 }) });
    h.window.DashboardCharts.updateCharts(samplePayload(), { tool: 'all' });
    const before = h.stored.get('aiud.allocationTarget');

    // Blank or whitespace-only min/max are rejected with a visible error and the saved band is untouched
    const blankCases = [['', '70'], ['60', ''], ['', ''], ['   ', '70'], ['60', '\t']];
    for (const [min, max] of blankCases) {
      h.mounts['allocation-min-input'].value = min;
      h.mounts['allocation-max-input'].value = max;
      h.mounts['allocation-target-form'].fire('submit');
      assert.equal(h.mounts['allocation-target-error'].hidden, false, `expected error for min=${JSON.stringify(min)} max=${JSON.stringify(max)}`);
      assert.ok(h.mounts['allocation-target-error'].textContent.length > 0);
      assert.equal(h.stored.get('aiud.allocationTarget'), before);
      assert.equal(h.mounts['readout-haiku'].textContent, '65.0%');
    }

    // Literal 0 is a valid bound and gets saved
    h.mounts['allocation-min-input'].value = '0';
    h.mounts['allocation-max-input'].value = '70';
    h.mounts['allocation-target-form'].fire('submit');
    assert.equal(h.mounts['allocation-target-error'].hidden, true);
    assert.equal(JSON.parse(h.stored.get('aiud.allocationTarget')).minPct, 0);
  },

  rerenderOnFilter() {
    const h = createHarness();
    h.window.DashboardCharts.updateCharts(samplePayload(), { tool: 'all' });
    assert.equal(h.mounts['readout-haiku'].textContent, '65.0%');

    // Open disclosure and verify aria-expanded toggles
    h.mounts['allocation-target-toggle'].fire('click');
    assert.equal(h.mounts['allocation-target-toggle'].getAttribute('aria-expanded'), 'true');
    assert.equal(h.mounts['allocation-target-panel'].hidden, false);

    // Filter to Claude-only where Haiku is 80/100 = 80.0%
    const filtered = {
      timeline: [{ date: '2026-09-01' }],
      model_index: { h: { model: 'Claude Haiku 4.5' }, s: { model: 'Claude Sonnet 4' } },
      timeline_by_model: {
        h: [{ total_tokens: 80, cached_input: 0 }],
        s: [{ total_tokens: 20, cached_input: 0 }],
      },
      models: [
        { model: 'Claude Haiku 4.5', total_tokens: 80, cached_input: 0 },
        { model: 'Claude Sonnet 4', total_tokens: 20, cached_input: 0 },
      ],
    };
    h.window.DashboardCharts.updateCharts(filtered, { tool: 'claude-code' });
    assert.equal(h.mounts['readout-haiku'].textContent, '80.0%');
    assert.equal(h.mounts['card-haiku-subtext'].textContent, 'Of all Claude tokens, above the 60–70% target');

    const checkboxValues = h.mounts['allocation-model-list']
      .querySelectorAll('input[type="checkbox"]')
      .map((cb) => cb.value);
    assert.deepEqual(checkboxValues, ['Claude Haiku 4.5', 'Claude Sonnet 4']);

    // Escape closes disclosure and returns focus
    h.mounts['allocation-target-panel'].fire('keydown', { key: 'Escape' });
    assert.equal(h.mounts['allocation-target-panel'].hidden, true);
    assert.equal(h.mounts['allocation-target-toggle'].getAttribute('aria-expanded'), 'false');
    assert.equal(h.mounts['allocation-target-toggle'].focused, true);
  },

  async dashboardStartupAndFilter() {
    const fetchCalls = [];
    const fixtures = {
      initial: {
        ...samplePayload(),
        summary: { call_count: 10, total_tokens: 400 },
        analytics: {},
        sessions: [],
        timezone: 'UTC',
        pricing: { __meta__: {} },
      },
      claudeTool: {
        timeline: [{ date: '2026-09-01' }],
        model_index: { h: { model: 'Claude Haiku 4.5' }, s: { model: 'Claude Sonnet 4' } },
        timeline_by_model: {
          h: [{ total_tokens: 50, cached_input: 0 }],
          s: [{ total_tokens: 50, cached_input: 0 }],
        },
        models: [
          { model: 'Claude Haiku 4.5', total_tokens: 50, cached_input: 0 },
          { model: 'Claude Sonnet 4', total_tokens: 50, cached_input: 0 },
        ],
        summary: { call_count: 4, total_tokens: 100 },
        analytics: {},
        sessions: [],
        timezone: 'UTC',
        pricing: { __meta__: {} },
      },
      range7d: {
        timeline: [{ date: '2026-09-02' }],
        model_index: { h: { model: 'Claude Haiku 4.5' }, s: { model: 'Claude Sonnet 4' } },
        timeline_by_model: {
          h: [{ total_tokens: 90, cached_input: 0 }],
          s: [{ total_tokens: 10, cached_input: 0 }],
        },
        models: [
          { model: 'Claude Haiku 4.5', total_tokens: 90, cached_input: 0 },
          { model: 'Claude Sonnet 4', total_tokens: 10, cached_input: 0 },
        ],
        summary: { call_count: 2, total_tokens: 100 },
        analytics: {},
        sessions: [],
        timezone: 'UTC',
        pricing: { __meta__: {} },
      },
    };

    const fetchImpl = async (url) => {
      fetchCalls.push(String(url));
      let body = fixtures.initial;
      if (String(url).includes('range=7d')) {
        body = fixtures.range7d;
      } else if (String(url).includes('tool=claude-code')) {
        body = fixtures.claudeTool;
      }
      return {
        ok: true,
        status: 200,
        headers: { get: () => null },
        async text() { return JSON.stringify(body); },
        async json() { return body; },
      };
    };

    const h = createHarness({ loadDashboard: true, fetchImpl });
    await h.startDashboard();

    assert.ok(fetchCalls.some((u) => u.startsWith('/api/usage?')), 'Startup should fetch /api/usage');
    assert.equal(h.mounts['card-haiku-label'].textContent, 'Haiku share');
    assert.equal(h.mounts['readout-haiku'].textContent, '65.0%');

    // Select custom target via UI: Claude Sonnet 4 with 20-40% target
    const checkboxes = h.mounts['allocation-model-list'].querySelectorAll('input[type="checkbox"]');
    checkboxes.find((cb) => cb.value === 'Claude Sonnet 4').checked = true;
    h.mounts['allocation-min-input'].value = '20';
    h.mounts['allocation-max-input'].value = '40';
    h.mounts['allocation-target-form'].fire('submit');
    assert.equal(h.mounts['card-haiku-label'].textContent, 'Claude Sonnet 4 share');
    assert.equal(h.mounts['readout-haiku'].textContent, '35.0%');

    // Tool filter change triggers real dashboard fetch and preserves custom target
    h.toolRadios[1].fire('click');
    await h.flushMicrotasks();
    assert.ok(fetchCalls.some((u) => u.includes('tool=claude-code')), 'Tool click should fetch filtered usage');
    assert.equal(h.mounts['card-haiku-label'].textContent, 'Claude Sonnet 4 share');
    assert.equal(h.mounts['readout-haiku'].textContent, '50.0%');
    assert.equal(h.mounts['card-haiku-subtext'].textContent, 'Of all Claude tokens, above the 20–40% target');

    // Time range filter change triggers real dashboard fetch and preserves custom target
    h.mounts['time-range-select'].value = '7d';
    h.mounts['time-range-select'].fire('change', { target: h.mounts['time-range-select'] });
    await h.flushMicrotasks();
    assert.ok(fetchCalls.some((u) => u.includes('range=7d')), 'Time range change should fetch filtered usage');
    assert.equal(h.mounts['card-haiku-label'].textContent, 'Claude Sonnet 4 share');
    assert.equal(h.mounts['readout-haiku'].textContent, '10.0%');
    assert.equal(h.mounts['card-haiku-subtext'].textContent, 'Of all Claude tokens, below the 20–40% target');
  },

  nullPercentages() {
    const { validateAllocationTarget } = createHarness().window.DashboardUtils;
    const bad = [
      { minPct: null, maxPct: 70 },
      { minPct: 60, maxPct: null },
      { minPct: undefined, maxPct: 70 },
      { minPct: true, maxPct: 70 },
      { minPct: 60, maxPct: false },
      { minPct: [], maxPct: 70 },
      { minPct: 60, maxPct: [70] },
    ];
    for (const raw of bad) {
      const result = validateAllocationTarget({ models: [], ...raw });
      assert.equal(result.valid, false, `expected rejection for ${JSON.stringify(raw)}`);
    }
    assert.equal(
      validateAllocationTarget({ models: [], minPct: null, maxPct: 70 }).error,
      'Enter both minimum and maximum percentages.',
    );
    assert.equal(validateAllocationTarget({ models: [], minPct: '0', maxPct: 70 }).valid, true);
    assert.equal(validateAllocationTarget({ models: [], minPct: 0, maxPct: '70' }).valid, true);
  },

  cachedExceedsTotalClamped() {
    const h = createHarness();
    const payload = {
      timeline: [{ date: '2026-09-01' }],
      model_index: { h: { model: 'Claude Haiku 4.5' }, s: { model: 'Claude Sonnet 4' } },
      timeline_by_model: {
        h: [{ total_tokens: 50, cached_input: 80 }],
        s: [{ total_tokens: 100, cached_input: 0 }],
      },
      models: [
        { model: 'Claude Haiku 4.5', total_tokens: 50, cached_input: 80 },
        { model: 'Claude Sonnet 4', total_tokens: 100, cached_input: 0 },
      ],
    };
    h.window.DashboardCharts.updateCharts(payload, { tool: 'all' });
    h.mounts['haiku-basis'].fire('click', { target: h.basisButtons[1] });
    // Haiku has no non-cache tokens (clamped to 0), so its share is 0 / 100, never negative.
    assert.equal(h.mounts['readout-haiku'].textContent, '0.0%');
  },

  trimmedModelNamesMatchSelection() {
    const saved = JSON.stringify({ preset: 'custom', models: ['claude-haiku-4'], minPct: 10, maxPct: 90 });
    const h = createHarness({ storedRaw: saved });
    const payload = {
      timeline: [{ date: '2026-09-01' }],
      model_index: { h: { model: 'claude-haiku-4 ' }, s: { model: 'Claude Sonnet 4' } },
      timeline_by_model: {
        h: [{ total_tokens: 50, cached_input: 0 }],
        s: [{ total_tokens: 50, cached_input: 0 }],
      },
      models: [
        { model: 'claude-haiku-4 ', total_tokens: 50, cached_input: 0 },
        { model: 'Claude Sonnet 4', total_tokens: 50, cached_input: 0 },
      ],
    };
    h.window.DashboardCharts.updateCharts(payload, { tool: 'all' });
    assert.equal(h.mounts['readout-haiku'].textContent, '50.0%');
  },
};

Promise.resolve(scenarios[scenario]()).catch((err) => {
  console.error(err);
  process.exit(1);
});
"""


def _run_node(scenario: str) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for allocation target tests")
    result = subprocess.run(
        [node, "-e", NODE_HARNESS, str(JS_DIR), scenario],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_cache_toggle_uses_the_landing_data_while_waiting_for_details() -> None:
    _run_node("basisWhileLoadingDetails")


def test_open_allocation_form_keeps_its_draft_when_details_arrive() -> None:
    _run_node("editingAcrossDetails")


def test_default_haiku_target_and_denominator() -> None:
    _run_node("defaultHaiku")


def test_custom_model_and_band_selection_and_safe_rendering() -> None:
    _run_node("customModelAndBand")


def test_persistence_in_local_storage() -> None:
    _run_node("persistence")


def test_reset_restores_haiku_default() -> None:
    _run_node("resetTarget")


def test_invalid_data_and_corrupt_storage_resilience() -> None:
    _run_node("invalidData")


def test_blank_percentage_inputs_rejected_and_literal_zero_accepted() -> None:
    _run_node("blankPercentages")


def test_null_and_non_numeric_percentages_rejected() -> None:
    _run_node("nullPercentages")


def test_cached_input_exceeding_total_tokens_is_clamped_to_zero() -> None:
    _run_node("cachedExceedsTotalClamped")


def test_untrimmed_model_name_matches_trimmed_selection() -> None:
    _run_node("trimmedModelNamesMatchSelection")


def test_rerender_on_filter_and_disclosure_accessibility() -> None:
    _run_node("rerenderOnFilter")


def test_dashboard_startup_and_filter_preserve_custom_target() -> None:
    _run_node("dashboardStartupAndFilter")


def test_index_html_has_accessible_allocation_target_disclosure() -> None:
    html = INDEX_HTML.read_text(encoding="utf-8")
    for token in (
        'id="card-haiku-label"',
        'id="allocation-target-toggle"',
        'aria-controls="allocation-target-panel"',
        'id="allocation-target-panel"',
        'id="allocation-target-form"',
        'id="allocation-model-list"',
        'id="allocation-min-input"',
        'id="allocation-max-input"',
        'id="allocation-target-error"',
        'id="allocation-target-reset"',
        'src="/static/js/allocation-targets.js"',
    ):
        assert token in html, f"Missing {token} in index.html"
