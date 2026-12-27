"""Exercise dashboard renderers through their public entry points in Node."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.parsers import aggregator
from src.parsers.contracts import CostEstimate, TokenUsage, UsageEvent, UsageSession
from src.usage_store import write_usage_sessions


NODE_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const [jsDir, scenario] = process.argv.slice(1);

function chartHarness(initialMode, { spark = false, basis, daily = false } = {}) {
  const mounts = {};
  const tasks = [];
  const drawn = [];
  const instances = new Map();
  const body = { appendChild(child) { this.lastChild = child; } };
  const handlers = {};
  const stored = new Map([['aiud.splitMode', initialMode], ['aiud.haikuShareCache', basis]]);
  function element(fields = {}) {
    const handlers = {};
    const attributes = {};
    const classes = new Set();
    return {
      dataset: {}, children: [], isConnected: true, innerHTML: '', textContent: '',
      querySelector() { return null; },
      contains() { return false; },
      hasAttribute(name) { return name in attributes; },
      getAttribute(name) { return attributes[name]; },
      setAttribute(name, value) { attributes[name] = value; },
      removeAttribute(name) { delete attributes[name]; },
      addEventListener(type, fn) { handlers[type] = fn; },
      fire(type, event) { if (handlers[type]) handlers[type](event); },
      classList: {
        add(name) { classes.add(name); },
        remove(name) { classes.delete(name); },
        contains(name) { return classes.has(name); },
        toggle(name, add) { if (add) classes.add(name); else classes.delete(name); },
      },
      ...fields,
    };
  }
  const frame = element({
    closest() { return null; },
    getBoundingClientRect() { return { top: 0, bottom: 200, left: 0, right: 400, width: 400, height: 200 }; },
    querySelector() { return this.children[0]; },
    appendChild(child) {
      this.children.push(child);
      child.remove = () => this.children.splice(this.children.indexOf(child), 1);
    },
  });
  const buttons = ['cost-tool', 'tokens-tool', 'tokens-model'].map((mode) => element({
    dataset: { mode }, closest() { return this; }, focus() { this.focused = true; },
  }));
  const basisButtons = ['include', 'exclude'].map((basis) => element({
    dataset: { basis }, closest() { return this; }, focus() { this.focused = true; },
  }));
  for (const id of ['donut-title', 'donut-subtitle', 'tool-donut-center', 'tool-donut-legend']) mounts[id] = element();
  mounts['split-mode'] = element({ querySelectorAll: () => buttons, contains: (node) => buttons.includes(node) });
  mounts['chart-cost-by-tool'] = element({ parentElement: frame, closest: () => frame,
    getBoundingClientRect: () => frame.getBoundingClientRect() });
  if (daily) {
    mounts['chart-daily'] = element({ parentElement: frame, closest: () => frame });
    mounts['daily-usage-heatmap'] = element({ closest: () => null,
      querySelectorAll: () => [], getBoundingClientRect: () => frame.getBoundingClientRect() });
  }
  if (spark) {
    mounts['sparkline-burn'] = element({ parentElement: frame, closest: () => frame });
    for (const id of ['haiku-row', 'card-haiku-subtext', 'haiku-breakdown', 'sparkline-haiku']) mounts[id] = element();
    mounts['readout-haiku'] = element({ closest: () => mounts['haiku-row'] });
    mounts['haiku-basis'] = element({ querySelectorAll: () => basisButtons, contains: (node) => basisButtons.includes(node) });
  }
  class Chart {
    static defaults = {
      font: {}, plugins: { legend: {}, tooltip: {} }, elements: { line: {} },
      transitions: { active: { animation: {} } }, animation: {},
    };
    static getChart() {}
    constructor(canvas, config) {
      Object.assign(this, { canvas, config, data: config.data, options: config.options });
      instances.set(canvas, this);
    }
    stop() {}
    update(mode) { drawn.push({ labels: [...this.data.labels], values: [...this.data.datasets[0].data], mode }); }
  }
  const window = {
    innerWidth: 1000, innerHeight: 800, console,
    localStorage: { getItem: (key) => stored.get(key), setItem: (key, value) => stored.set(key, value) },
    matchMedia() { return { matches: true }; }, addEventListener() {},
    requestIdleCallback(callback) { tasks.push(callback); },
    clearTimeout() {},
  };
  const document = {
    readyState: 'complete', documentElement: {}, activeElement: body, body,
    addEventListener(type, fn) { (handlers[type] ||= []).push(fn); },
    querySelectorAll(selector) { return selector.includes('#model-ledger') ? ledgers : []; },
    getElementById: (id) => mounts[id] || null, createElement: () => element({ style: {} }),
  };
  const ledgers = [];
  const context = vm.createContext({
    window, document, Chart,
    console: { error(...args) { throw new Error(args.join(' ')); } },
    getComputedStyle() { return { getPropertyValue() { return '#fff'; } }; },
  });
  for (const name of ['utils', 'sparklines', 'charts', 'linked', 'tables']) vm.runInContext(fs.readFileSync(`${jsDir}/${name}.js`, 'utf8'), context);
  return {
    ...window, mounts, frame, buttons, basisButtons, stored, drawn,
    ledger(key) {
      const row = element({ dataset: { modelKey: key }, closest: () => null });
      ledgers.push(row);
      return row;
    },
    enterTool(tool) {
      handlers['dashboard:tool-focus'].forEach((fn) => fn({ detail: { tool, interaction: 'enter' } }));
    },
    enterModel(model) {
      handlers['dashboard:tool-focus'].forEach((fn) => fn({ detail: { model, interaction: 'enter' } }));
    },
    donut() { return instances.get(mounts['chart-cost-by-tool']); },
    dailyChart() { return instances.get(mounts['chart-daily']); },
    tooltip(index) {
      const chart = this.donut();
      chart.config.options.plugins.tooltip.external({
        chart, tooltip: { dataPoints: [{ dataIndex: index }], getActiveElements: () => [index], caretX: 0, caretY: 0 },
      });
      return body.lastChild.innerHTML;
    },
    click(index) { mounts['split-mode'].fire('click', { target: buttons[index] }); },
    flush() { while (tasks.length) tasks.shift()(); },
  };
}

function splitModes() {
  const h = chartHarness('invalid');
  const chart = h.DashboardCharts;
  const claude = 'claude-code';
  const model = (tool, name, tokens) => ({ key: `${tool}|${name}`, tool, model: name, total_tokens: tokens });
  const models = [model(claude, 'Opus', 400), model('codex', 'gpt-first', 300), model(claude, 'Haiku', 150),
    model('codex', 'gpt-second', 100), model('antigravity', 'Gemini', 30), model(claude, 'Sonnet', 15),
    model(claude, 'Claude misc', 5)];
  const tool_costs = [{ tool: claude, cost_cached_usd: 3, total_tokens: 570 },
    { tool: 'codex', cost_cached_usd: 5, total_tokens: 400 },
    { tool: 'antigravity', cost_cached_usd: 1, total_tokens: 30 }];
  chart.updateCharts({ models, tool_costs }, { tool: 'all' });
  h.flush();
  assert.equal(h.mounts['donut-title'].textContent, 'Cost by tool');
  assert.deepEqual(h.drawn.at(-1).values, [5, 3, 1]);
  assert.equal(h.buttons[0].getAttribute('aria-checked'), 'true');

  h.mounts['split-mode'].fire('keydown', { target: h.buttons[0], key: 'ArrowRight', preventDefault() {} });
  assert.equal(h.mounts['donut-title'].textContent, 'Tokens by tool');
  assert.deepEqual(h.drawn.at(-1).values, [570, 400, 30]);
  assert.match(h.mounts['tool-donut-center'].innerHTML, />1\.0K<.*>3 tools</);
  assert.equal(h.buttons[1].focused, true);
  assert.deepEqual(h.buttons.map((button) => button.tabIndex), [-1, 0, -1]);

  h.click(2);
  assert.equal(h.stored.get('aiud.splitMode'), 'tokens-model');
  assert.deepEqual(h.drawn.at(-1), { labels: ['Opus', 'Haiku', 'gpt-first', 'gpt-second', 'Gemini', 'Other models (2)'],
    values: [400, 150, 300, 100, 30, 20], mode: 'none' });
  assert.match(h.mounts['tool-donut-center'].innerHTML, />1\.0K<.*>7 models</);
  assert.match(h.mounts['tool-donut-legend'].innerHTML, /data-model-key="claude-code\|Opus"/);
  assert.doesNotMatch(h.mounts['tool-donut-legend'].innerHTML, /data-tool=/);
  chart.setFocus({ type: 'model', key: `${claude}|Sonnet`, tool: claude, label: 'Sonnet', tokens: 15, cost: 2 });
  h.flush();
  assert.match(h.mounts['tool-donut-center'].innerHTML, />15<.*>Sonnet</);
  h.click(1);
  assert.match(h.mounts['tool-donut-center'].innerHTML, />15<.*>Sonnet</);
  chart.setFocus(null);

  const restored = chartHarness(h.stored.get('aiud.splitMode'));
  assert.equal(restored.mounts['donut-title'].textContent, 'Tokens by tool');
  restored.DashboardCharts.updateCharts({ sessions: [{ tool: claude, total_tokens: 110 }] }, { tool: claude });
  restored.flush();
  assert.deepEqual(restored.drawn.at(-1).values, [110]);
  assert.match(restored.mounts['tool-donut-center'].innerHTML, />110<.*>Claude Code</);
  assert.equal(restored.mounts['donut-subtitle'].textContent, 'Filtered to Claude Code. Choose Models to split it.');
  restored.click(0);
  assert.match(restored.frame.children[0].textContent, /^No priced usage/);

  chart.updateCharts({ models: models.slice(0, 6) }, { tool: 'all' });
  h.click(2);
  h.flush();
  assert.deepEqual(h.drawn.at(-1).values, [400, 150, 15, 300, 100, 30]);
  assert.doesNotMatch(h.mounts['tool-donut-legend'].innerHTML, /Other models/);
  chart.updateCharts({}, { tool: 'all' });
  h.flush();
  assert.equal(h.frame.children[0].textContent, 'No usage in this period');
  assert.equal(h.mounts['tool-donut-center'].innerHTML, '');
}

const sharedSonnet = {
  key: 'claude|Sonnet', model: 'Sonnet', tool: 'all', provider: 'claude', total_tokens: 120,
  est_cost_cached_usd: 3, call_count: 2, tools: [
    { tool: 'antigravity', total_tokens: 100, cost_cached_usd: 2, call_count: 1 },
    { tool: 'claude-code', total_tokens: 20, cost_cached_usd: 1, call_count: 1 },
  ],
};

function sharedModelLabels() {
  const h = chartHarness('tokens-model');
  h.DashboardCharts.updateCharts({ models: [sharedSonnet] }, { tool: 'all' });
  h.flush();
  assert.deepEqual(h.drawn.at(-1).values, [120]);
  assert.match(h.mounts['tool-donut-legend'].innerHTML, /chart-dot--claude-2.*Sonnet.*Multiple tools/);
  const tooltip = h.tooltip(0);
  assert.match(tooltip, />Tool<.*>Multiple tools</);
  assert.match(tooltip, />Antigravity 100 · Claude Code 20</);
  const ledger = { setAttribute() {} };
  h.DashboardTables.renderModelLedger([sharedSonnet], ledger);
  assert.match(ledger.innerHTML, /class="ledger__tool">Multiple tools</);
}

function sharedModelToolFocus() {
  const h = chartHarness('tokens-model');
  const ledger = h.ledger(sharedSonnet.key);
  const payload = { models: [sharedSonnet], tool_costs: sharedSonnet.tools };
  h.DashboardLinked.update(payload, { tool: 'all' });
  h.DashboardCharts.updateCharts(payload, { tool: 'all' });
  h.flush();

  for (const [tool, tokens, label] of [['claude-code', 20, 'Claude Code'], ['antigravity', 100, 'Antigravity']]) {
    h.enterTool(tool);
    h.flush();
    assert.match(h.mounts['tool-donut-center'].innerHTML, new RegExp('>' + tokens + '<.*>' + label + '<'));
    assert.ok(ledger.classList.contains('is-focused'));
    assert.equal(h.donut().data.datasets[0].offset({ dataIndex: 0 }), 10);
  }
  h.DashboardCharts.updateCharts({ models: [sharedSonnet] }, { tool: 'all' });
  h.flush();
  h.click(1);
  assert.deepEqual(h.drawn.at(-1).values, [100, 20]);
  h.click(0);
  assert.deepEqual(h.drawn.at(-1).values, [2, 1]);
}

function legacyModelShares() {
  function probe(tools) {
    const h = chartHarness('tokens-tool');
    const codex = { key: 'codex|gpt', model: 'gpt', tool: 'codex', total_tokens: 50, est_cost_cached_usd: 1 };
    const sonnet = { ...sharedSonnet, tools };
    const payload = { models: [sonnet, codex] };
    h.DashboardLinked.update(payload, { tool: 'all' });
    h.DashboardCharts.updateCharts(payload, { tool: 'all' });
    h.flush();
    const tokens = h.drawn.at(-1).values;
    h.click(0);
    const cost = h.drawn.at(-1).values;
    h.click(2);
    h.enterTool('other');
    h.flush();
    return { tokens, cost, focused: />120<.*>Other</.test(h.mounts['tool-donut-center'].innerHTML) };
  }
  const expected = { tokens: [120, 50], cost: [3, 1], focused: true };
  assert.deepEqual([probe(undefined), probe([])], [expected, expected]);
}

const emptyToolShare = { tool: 'codex', total_tokens: 0, cost_cached_usd: 0, call_count: 0 };
const unknownToolShares = [
  { tool: 'vendor-a', total_tokens: 100, cost_cached_usd: 1.5, call_count: 1 },
  { tool: 'vendor_b', total_tokens: 20, cost_cached_usd: 0.5, call_count: 1 },
];

function modelSplitOmitsZeroShares() {
  const h = chartHarness('tokens-model');
  h.DashboardCharts.updateCharts({ models: [{ ...sharedSonnet, tools: [...sharedSonnet.tools, emptyToolShare] }] }, { tool: 'all' });
  h.flush();
  assert.match(h.tooltip(0), />Antigravity 100 · Claude Code 20</);
}

function modelSplitNamesUnknownTools() {
  const h = chartHarness('tokens-model');
  h.DashboardCharts.updateCharts({ models: [{ ...sharedSonnet, tools: unknownToolShares }] }, { tool: 'all' });
  h.flush();
  assert.match(h.tooltip(0), />Vendor A 100 · Vendor B 20</);
}

function receiptToolSplit() {
  function render(tools) {
    function element() {
      return {
        dataset: {}, children: [], firstElementChild: { classList: { add() {} } },
        classList: { toggle() {} }, setAttribute() {},
        append(...children) { this.children.push(...children); },
        replaceChildren(...children) { this.children = children; },
      };
    }
    const children = new Map(['paper', 'lines', 'summary', 'empty'].map((part) => ['.receipt__' + part, element()]));
    const receipt = { ...element(), tagName: 'SECTION', querySelector: (key) => children.get(key) };
    const window = { matchMedia: () => ({ matches: true }) };
    const document = { getElementById: () => receipt, createElement: element };
    const context = vm.createContext({ window, document });
    for (const name of ['utils', 'receipt']) vm.runInContext(fs.readFileSync(`${jsDir}/${name}.js`, 'utf8'), context);
    const model = { ...sharedSonnet, model: 'claude-sonnet-5-5', est_cost_cached_usd: 2, tools };
    window.DashboardReceipt.update({ models: [model], summary: { cost_cached_usd: 2 } });
    return children.get('.receipt__lines').children[0].title;
  }
  const expected = 'claude-sonnet-5-5, Multiple tools (Antigravity 100 · Claude Code 20). 120 tokens. $2.';
  assert.equal(render(sharedSonnet.tools), expected);
  assert.equal(render([...sharedSonnet.tools, emptyToolShare]), expected);
  assert.equal(render(unknownToolShares), 'claude-sonnet-5-5, Multiple tools (Vendor A 100 · Vendor B 20). 120 tokens. $2.');
}

function toolDailyFocus() {
  const { payload, dailyDate, expectedDaily, heatmapDate, expectedHeatmap, checkModel } = JSON.parse(fs.readFileSync(0, 'utf8'));
  const h = chartHarness('tokens-model', { daily: true });
  h.DashboardLinked.update(payload, { tool: 'all' });
  h.DashboardCharts.updateCharts(payload, { tool: 'all' });
  h.flush();
  h.enterTool('claude-code');
  h.flush();

  function dailyMetrics() {
    const { labels, datasets } = h.dailyChart().data;
    return ['Focused tokens', 'Focused API calls', 'Focused spent'].map((label) => (
      datasets.find((dataset) => dataset.label === label)?.data[labels.indexOf(dailyDate)] ?? null
    ));
  }
  function heatmapMetrics() {
    const heatmap = h.mounts['daily-usage-heatmap'].innerHTML;
    const cell = [...heatmap.matchAll(/aria-label="([^"]+)" data-date="([^"]+)"/g)]
      .find((match) => match[2] === heatmapDate);
    const [, cost, calls, tokens] = cell?.[1].match(/\$(\d+\.\d+) spent, (\d+) calls, (\d+) tokens/) || [];
    return [Number(tokens), Number(calls), Number(cost)];
  }
  assert.deepEqual({ daily: dailyMetrics(), heatmap: heatmapMetrics() }, { daily: expectedDaily, heatmap: expectedHeatmap });
  if (checkModel) {
    const sonnet = payload.models.find((model) => model.tool === 'all');
    h.enterModel(sonnet.key);
    h.flush();
    assert.deepEqual(dailyMetrics(), [120, 2, 1.2]);
    assert.deepEqual(heatmapMetrics(), [120, 2, 1.2]);
  }
}

function sharedOtherModels() {
  const h = chartHarness('tokens-model');
  const models = Array.from({ length: 5 }, (_, index) => ({
    key: 'codex|' + index, model: 'gpt-' + index, tool: 'codex', total_tokens: 200 - index,
  }));
  models.push(sharedSonnet, { key: 'codex|small', model: 'gpt-small', tool: 'codex', total_tokens: 1 });
  const payload = { models, tool_costs: sharedSonnet.tools };
  h.DashboardLinked.update(payload, { tool: 'all' });
  h.DashboardCharts.updateCharts(payload, { tool: 'all' });
  h.flush();
  assert.equal(h.drawn.at(-1).values.at(-1), 121);
  h.enterTool('claude-code');
  h.flush();
  assert.match(h.mounts['tool-donut-center'].innerHTML, />20<.*>Claude Code</);
  assert.equal(h.donut().data.datasets[0].offset({ dataIndex: 5 }), 10);
  assert.match(h.tooltip(5), />Antigravity 100 · Claude Code 20 · Codex 1</);
}

function haikuShare() {
  const h = chartHarness(null, { spark: true });
  const tier = h.DashboardUtils.modelTier;
  assert.deepEqual(['Claude Opus 5.5', 'claude-HAIKU', 'SONNET', 'claude-extra', 'gpt', 'Gemini', null].map(tier),
    ['opus', 'haiku', 'sonnet', 'claude', null, null, null]);
  const timeline = Array.from({ length: 5 }, (_, i) => ({ date: `2026-09-0${i + 1}` }));
  const model_index = { h: { model: 'Haiku' }, s: { model: 'Sonnet' }, g: { model: 'Gemini' } };
  const daily = (values) => values.map((total_tokens) => ({ total_tokens }));
  const timeline_by_model = { h: daily([6, 7, 0, 0, 6]), s: daily([4, 3, 0, 10, 4]), g: daily([90, 90, 90, 90, 90]) };
  const render = (tokens, otherClaude = 0) => {
    const models = [{ model: 'Haiku', total_tokens: tokens }, { model: 'Sonnet', total_tokens: 10000 - tokens - otherClaude },
      { model: 'claude-extra', total_tokens: otherClaude }, { model: 'Gemini', total_tokens: 90000 }];
    h.DashboardCharts.updateCharts({ timeline, model_index, timeline_by_model, models }, { tool: 'all' });
    h.flush();
  };
  for (const [tokens, display, status] of [[5994, '59.9%', 'below'], [5996, '60.0%', 'within'],
    [7000, '70.0%', 'within'], [7006, '70.1%', 'above']]) {
    render(tokens, 10);
    assert.equal(h.mounts['readout-haiku'].textContent, display);
    assert.equal(h.mounts['card-haiku-subtext'].textContent, `Of all Claude tokens, ${status} the 60–70% target`);
  }
  const row = h.mounts['haiku-row'];
  assert.equal(row.getAttribute('title'), h.mounts['haiku-breakdown'].textContent);
  assert.match(row.getAttribute('title'), /Haiku .*Sonnet .*Other Claude 10/);
  const svg = h.mounts['sparkline-haiku'].innerHTML;
  assert.equal((svg.match(/class="spark-band"/g) || []).length, 1);
  assert.match(svg, /class="spark-band" y="9\.80".* height="2\.10"/);
  assert.match(svg, /points="3\.00,11\.90 25\.50,9\.80"/);
  assert.match(svg, /points="70\.50,24\.50 93\.00,11\.90"/);
  assert.doesNotMatch(svg, /<path|48\.00,/);
  h.DashboardCharts.updateCharts({
    models: [{ model: 'Haiku', total_tokens: 13 }], timeline: timeline.slice(0, 3), model_index,
    timeline_by_model: { h: daily([6, 0, 7]) },
  });
  h.flush();
  assert.match(h.mounts['sparkline-haiku'].innerHTML, /<circle cx="3\.00" cy="3\.50" r="0\.75"/);
  assert.match(h.mounts['sparkline-haiku'].innerHTML, /<circle cx="93\.00" cy="3\.50" r="2\.5"/);

  h.DashboardCharts.updateCharts({ models: [{ model: 'GPT', total_tokens: 100 }] });
  h.flush();
  assert.equal(h.mounts['readout-haiku'].textContent, '–');
  assert.equal(h.mounts['card-haiku-subtext'].textContent, 'No Claude tokens in this view');
  assert.ok(row.classList.contains('is-empty'));
  assert.equal(h.mounts['sparkline-haiku'].innerHTML, '');
  assert.equal(row.getAttribute('title'), undefined);
  h.DashboardCharts.updateCharts({});
  h.flush();
  assert.equal(h.mounts['card-haiku-subtext'].textContent, 'No data yet');
}

function haikuCacheBasis() {
  const h = chartHarness(null, { spark: true, basis: 'invalid' });
  const models = [{ model: 'Haiku', total_tokens: 8, cached_input: 2 },
    { model: 'Claude Opus', total_tokens: 12, cached_input: 8 },
    { model: 'Gemini', total_tokens: 100, cached_input: 0 }];
  const payload = {
    models, timeline: [{ date: '2026-09-01' }, { date: '2026-09-02' }],
    model_index: { h: { model: 'Haiku' }, o: { model: 'Claude Opus' } },
    timeline_by_model: {
      h: [{ total_tokens: 4, cached_input: 0 }, { total_tokens: 4, cached_input: 2 }],
      o: [{ total_tokens: 6, cached_input: 3 }, { total_tokens: 6, cached_input: 5 }],
    },
  };
  h.DashboardCharts.updateCharts(payload);
  h.flush();
  assert.equal(h.mounts['readout-haiku'].textContent, '40.0%');
  assert.deepEqual(h.basisButtons.map((button) => button.tabIndex), [0, -1]);
  h.mounts['haiku-basis'].fire('keydown', { target: h.basisButtons[0], key: 'ArrowRight', preventDefault() {} });
  assert.deepEqual(h.basisButtons.map((button) => button.tabIndex), [-1, 0]);
  assert.equal(h.basisButtons[1].focused, true);
  assert.equal(h.stored.get('aiud.haikuShareCache'), 'exclude');
  assert.equal(h.mounts['readout-haiku'].textContent, '60.0%');
  assert.equal(h.mounts['card-haiku-subtext'].textContent, 'Of Claude tokens without cache reads, within the 60–70% target');
  assert.equal(h.mounts['haiku-breakdown'].textContent, 'Haiku 6, Opus 4 (without cache reads)');
  assert.match(h.mounts['sparkline-haiku'].innerHTML, /points="3\.00,12\.50 93\.00,10\.50"/);

  const restored = chartHarness(null, { spark: true, basis: h.stored.get('aiud.haikuShareCache') });
  delete payload.timeline_by_model.h[0].cached_input;
  restored.DashboardCharts.updateCharts(payload);
  restored.flush();
  assert.equal(restored.basisButtons[1].getAttribute('aria-checked'), 'true');
  assert.equal(restored.mounts['readout-haiku'].textContent, '60.0%');
  assert.equal(restored.mounts['sparkline-haiku'].innerHTML, '');

  restored.DashboardCharts.updateCharts({ models: [{ model: 'Haiku', total_tokens: 12, cached_input: 12 }] });
  restored.flush();
  assert.equal(restored.mounts['readout-haiku'].textContent, '–');
  assert.equal(restored.mounts['card-haiku-subtext'].textContent, 'No Claude tokens without cache reads in this view');
}

function spendHarness() {
  const window = {};
  const context = vm.createContext({ window });
  for (const name of ['utils', 'analytics']) vm.runInContext(fs.readFileSync(`${jsDir}/${name}.js`, 'utf8'), context);
  const ctx = { driversSubtitle: {}, driversContent: {}, comparisonContent: {} };
  const render = (rows, periodTotals) => {
    const [current, previous] = periodTotals || [1, 2].map((index) => (
      Number(rows.reduce((sum, row) => sum + row[index], 0).toFixed(6))
    ));
    const previousModels = [];
    ctx.models = [];
    for (const row of rows) {
      const [model, now, before, nowTokens = now ? 100 : undefined, beforeTokens = before ? 100 : undefined,
        nowCalls, beforeCalls, tool = 'codex'] = row;
      const identity = { key: `codex|${model}`, model, tool };
      if (nowTokens !== undefined) ctx.models.push({ ...identity, est_cost_cached_usd: now, total_tokens: nowTokens, call_count: nowCalls });
      if (beforeTokens !== undefined) previousModels.push({ ...identity, cost_cached_usd: before, total_tokens: beforeTokens, call_count: beforeCalls });
    }
    ctx.lastTotals = { current, previous, delta: Number((current - previous).toFixed(6)) };
    window.DashboardAnalytics.updateAnalytics({ comparison: {
      label: 'previous 30 days', current: { cost_cached_usd: current },
      previous: { cost_cached_usd: previous, models: previousModels },
      delta: { cost_cached_usd: Number((current - previous).toFixed(6)) },
    } }, {}, ctx);
    return ctx.driversContent.innerHTML || '';
  };
  return { ctx, render, analytics: window.DashboardAnalytics };
}

// Net change is comparison.delta.cost_cached_usd rounded once (cents when both totals and the
// change are material, else 4 decimals below $1), in 1/10,000-dollar units.
function expectedNetUnits({ current, previous, delta }) {
  const material = Math.abs(delta) >= 0.01 && current >= 1 && previous >= 1;
  const cents = material || Math.abs(delta) >= 1;
  const micros = Math.round(Math.abs(delta) * 1e6);
  const steps = Math.round(micros / (cents ? 1e4 : 1e2));
  return Math.sign(delta) * steps * (cents ? 100 : 1);
}

function spendDrivers() {
  const { ctx, render, analytics } = spendHarness();
  const fixture = [
    ['A', 15.0049, 3], ['B', 8.0049, 0], ['C', 0, 6.001],
    ['D', 5.0049, 1], ['E', 4.0049, 1], ['F', 3.0049, 1],
    ['G', 1.25, 1], ['H', 1.004, 1], ['I', 1.002, 1],
  ];
  const markup = render(fixture);
  assert.equal(ctx.driversSubtitle.textContent, 'Change in estimated cost by model, compared with the previous 30 days');
  assert.deepEqual([...markup.matchAll(/class="drivers__name">([A-Z])</g)].map((match) => match[1]), ['A', 'B', 'C', 'D', 'E', 'F']);
  assert.match(markup, /3 other models/);
  assert.match(markup, /new this period[\s\S]*?drivers__before">–</);
  assert.match(markup, /not used this period[\s\S]*?class="cell-num">–</);
  assert.match(markup, /drivers__bar--increase" style="width:50%"/);
  assert.match(markup, /drivers__bar--decrease/);
  assert.doesNotMatch(markup, /data-model-key/);
  function checkTotal(html) {
    const deltas = driverChanges(html).map(displayedCostUnits);
    const delta = deltas.pop();
    assert.equal(deltas.reduce((sum, number) => sum + number, 0), delta);
    const [current, before] = [...ctx.comparisonContent.innerHTML.matchAll(/class="cell-num[^\"]*">(\$[^<]+)</g)];
    assert.equal(delta, expectedNetUnits(ctx.lastTotals));
    const footer = html.split('<tfoot>')[1];
    assert.ok(footer.includes(current[1]) && footer.includes(before[1]));
  }
  checkTotal(markup);
  checkTotal(render(fixture.slice(0, 6)));
  checkTotal(render([['A', 2.001, 0], ['B', 0.005, 0], ['C', 0, 2.004]]));
  assert.deepEqual(driverChanges(render([['A', 1.004, 1]])), ['+$0.0040', '+$0.0040']);
  assert.match(render([['A', 1, 1]]), /Spend by model didn't change\./);
  analytics.updateAnalytics({ comparison: null }, {}, ctx);
  assert.match(ctx.driversContent.innerHTML, /All time has no previous period/);
  assert.doesNotMatch(ctx.driversContent.innerHTML, /<table/);
}

function driverChanges(html) {
  return [...html.matchAll(/class="drivers__amount">([^<]+)</g)].map((match) => match[1]);
}

function displayedCostUnits(text) {
  return Math.round(Number(text.replace(/[$,]/g, '').replace('−', '-')) * 10000);
}

function spendDriverRounding() {
  const { ctx, render } = spendHarness();
  const html = render([['A', 1.005, 0], ['B', 0, 1.00005]]);
  const costRow = ctx.comparisonContent.innerHTML.match(/Est\. cost<\/th>\s*<td[^>]*>([^<]+)<\/td>\s*<td[^>]*>([^<]+)/);
  assert.deepEqual(costRow.slice(1), ['$1.01', '$1.00']);
  const changes = driverChanges(html);
  assert.equal(changes.pop(), '+$0.0050');
  assert.equal(changes.reduce((sum, amount) => sum + displayedCostUnits(amount), 0), 50);

  // The net is the authoritative delta rounded once, so rows and footer share it.
  assert.deepEqual(driverChanges(render([['A', 2.5, 0.1234]])), ['+$2.38', '+$2.38']);
}

function spendDriverSubcentRemainder() {
  const { render } = spendHarness();
  const html = render([['A', 0.004, 0], ['B', 0.004, 0], ['C', 0.004, 0]]);
  const label = html.match(/class="drivers__remainder">\s*<th[^>]*>([^<]+)/)?.[1] || html.replace(/<[^>]+>/g, '');
  assert.equal(label, '3 other models');
  assert.deepEqual(driverChanges(html), ['+$0.0120', '+$0.0120']);
  assert.doesNotMatch(html, /drivers__name|drivers__bar/);
  assert.match(render([['A', 0.004, 0]]), />1 other model</);
  assert.match(render([['A', 0.004, 0], ['B', 0, 0.004]]), /Spend by model didn't change\./);
}

function driverBodyRows(html) {
  const body = html.match(/<tbody>([\s\S]*?)<\/tbody>/)?.[1] || '';
  return [...body.matchAll(/<tr[^>]*>([\s\S]*?)<\/tr>/g)].map((match) => {
    const markup = match[1];
    const name = markup.match(/class="drivers__name">([^<]+)/)?.[1] || markup.match(/<th scope="row">([^<]+)/)?.[1];
    return { name, markup, amount: driverChanges(markup)[0] };
  });
}

function driverSignRegression() {
  const { render } = spendHarness();
  const html = render([['A', 0.006716, 0.004219], ['B', 0.331066, 0.005958],
    ['C', 0.008122, 0.002569], ['D', 7.799037, 0.103146]]);
  const row = driverBodyRows(html).find((row) => row.name === 'C');
  assert.match(row.markup, /drivers__bar--increase/);
  assert.ok(displayedCostUnits(row.amount) > 0, `C increased but rendered ${row.amount}`);
}

function driverRemainderSignRegression() {
  const { render } = spendHarness();
  const html = render([['A', 3, 2], ['B', 0.0050, 0.0069]]);
  const row = driverBodyRows(html).find((row) => row.name === '1 other model');
  assert.match(row.markup, />\$0\.0050<[\s\S]*>\$0\.0069</);
  assert.ok(displayedCostUnits(row.amount) < 0, `Remainder decreased but rendered ${row.amount}`);
}

function driverRoundingRow() {
  const { ctx, render } = spendHarness();
  const html = render([['A', 10.0021, 9.0019], ['B', 5.0, 5.0035]]);
  const rows = driverBodyRows(html);
  assert.deepEqual(rows.map((row) => row.name), ['A', '1 other model', 'Rounding']);
  const net = displayedCostUnits(driverChanges(html.split('<tfoot>')[1]).at(-1));
  assert.equal(net, expectedNetUnits(ctx.lastTotals));
  assert.equal(rows.reduce((sum, row) => sum + displayedCostUnits(row.amount), 0), net);
  assert.doesNotMatch(rows.at(-1).markup, /drivers__bar/);
}

function driverUnattributedRow() {
  const { render } = spendHarness();
  const html = render([], [2.50, 0.1234]);
  const rows = driverBodyRows(html);
  assert.deepEqual(rows.map((row) => [row.name, row.amount]), [['Unattributed', '+$2.38']]);
  assert.deepEqual(driverChanges(html), ['+$2.38', '+$2.38']);
  assert.doesNotMatch(rows[0].markup, /drivers__bar/);
}

function driverRoundingInvariants() {
  const { ctx, render } = spendHarness();
  let seed = 0xa27f043d;
  const random = () => {
    seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
    return seed / 2 ** 32;
  };
  const cost = () => Math.floor(random() * [9000, 80000, 1200000, 8000000][Math.floor(random() * 4)]) / 1e6;
  for (let trial = 0; trial < 2000; trial += 1) {
    const fixture = Array.from({ length: 1 + Math.floor(random() * 9) }, (_, index) => [`Model ${index}`, cost(), cost()]);
    const html = render(fixture);
    const rows = driverBodyRows(html);
    const difference = expectedNetUnits(ctx.lastTotals);
    const footer = driverChanges(html.split('<tfoot>')[1] || '').map(displayedCostUnits);
    const context = `trial ${trial}: ${JSON.stringify(fixture)}`;
    assert.equal(footer[0] ?? 0, difference, context);
    assert.equal(rows.reduce((sum, row) => sum + displayedCostUnits(row.amount), 0), difference, context);
    const visible = new Set(rows.map((row) => row.name));
    const deltaMicros = ([, current, previous]) => Math.round((current - previous) * 1e6);
    for (const row of rows) {
      const units = displayedCostUnits(row.amount);
      assert.notEqual(units, 0, `${context}: ${row.name} rendered ${row.amount}`);
      assert.match(row.amount, Math.abs(units) >= 10000 ? /\.\d{2}$/ : /\.\d{4}$/, `${context}: ${row.name} rendered ${row.amount}`);
      const raw = fixture.find(([name]) => name === row.name);
      const delta = raw ? deltaMicros(raw) : / other models?$/.test(row.name)
        ? fixture.filter(([name]) => !visible.has(name)).reduce((sum, model) => sum + deltaMicros(model), 0)
        : null;
      if (delta === null) continue;
      assert.equal(Math.sign(units), Math.sign(delta), `${context}: ${row.name} rendered ${row.amount}`);
      const step = Math.abs(delta) >= 1e6 ? 100 : 1;
      const rounded = Math.sign(delta) * Math.round(Math.abs(delta) / (step * 100)) * step;
      assert.ok(Math.abs(units - rounded) <= step, `${context}: ${row.name} moved from ${rounded} to ${units}`);
    }
  }
}

function driverRepro1a() {
  const { render } = spendHarness();
  const html = render([['A', 10.0149, 5], ['B', 20.0149, 10]]);
  const rows = driverBodyRows(html);
  assert.deepEqual(rows.map((row) => row.name), ['B', 'A']);
  assert.ok(
    (rows[0].amount === '+$10.02' && rows[1].amount === '+$5.01')
    || (rows[0].amount === '+$10.01' && rows[1].amount === '+$5.02'),
    `unexpected rows: ${JSON.stringify(rows.map((r) => [r.name, r.amount]))}`,
  );
  for (const row of rows) assert.match(row.amount, /\.\d{2}$/);
  const changes = driverChanges(html);
  assert.equal(changes.pop(), '+$15.03');
  assert.equal(changes.reduce((sum, amount) => sum + displayedCostUnits(amount), 0), 150300);
}

function driverRepro1b() {
  const { render } = spendHarness();
  const html = render([
    ['M0', 122.130544, 52.647931],
    ['M1', 73.847377, 67.497424],
    ['M2', 4.278425, 130.036665],
  ]);
  const rows = driverBodyRows(html);
  for (const row of rows) {
    if (row.name === 'Rounding') continue;
    assert.ok(Math.abs(displayedCostUnits(row.amount)) >= 10000);
    assert.match(row.amount, /\.\d{2}$/, `${row.name} rendered ${row.amount}`);
  }
  const footer = driverChanges(html.split('<tfoot>')[1] || '');
  assert.equal(footer[0], '−$49.93');
  assert.equal(rows.reduce((sum, row) => sum + displayedCostUnits(row.amount), 0), displayedCostUnits(footer[0]));
}

function driverRepro1c() {
  const { render } = spendHarness();
  const html = render([['A', 3, 2], ['B', 0.0050, 0.0069]]);
  const rows = driverBodyRows(html);
  assert.equal(rows.find((row) => row.name === 'A')?.amount, '+$1.00');
  const rest = rows.filter((row) => row.name !== 'A');
  assert.ok(rest.some((row) => row.name === '1 other model') && rest.some((row) => row.name === 'Rounding'));
  for (const row of rest) assert.match(row.amount, /\.\d{4}$/);
  assert.equal(rest.reduce((sum, row) => sum + displayedCostUnits(row.amount), 0), 0);
  const footer = driverChanges(html.split('<tfoot>')[1] || '');
  assert.equal(footer[0], '+$1.00');
  assert.equal(rows.reduce((sum, row) => sum + displayedCostUnits(row.amount), 0), displayedCostUnits(footer[0]));
}

function driverRepro1dBoundary() {
  const { render } = spendHarness();
  const html = render([['A', 0.99994, 0], ['B', 1.004, 0]], [2.00, 0]);
  assert.deepEqual(driverBodyRows(html).map((row) => [row.name, row.amount]), [
    ['B', '+$1.00'],
    ['A', '+$0.9999'],
    ['Rounding', '+$0.0001'],
  ]);
  const subDollarHtml = render([['A', 0.99994, 0], ['B', 0.5, 0]], [1.50, 0]);
  assert.deepEqual(driverBodyRows(subDollarHtml).map((row) => [row.name, row.amount]), [
    ['A', '+$0.9999'],
    ['B', '+$0.5000'],
    ['Rounding', '+$0.0001'],
  ]);
}

function driverZeroRoundedRemainderOmitted() {
  const { render } = spendHarness();
  const html = render([['A', 5, 1], ['B', 1.00002, 1]], [6.005, 2.00]);
  assert.deepEqual(driverBodyRows(html).map((row) => [row.name, row.amount]), [
    ['A', '+$4.00'],
    ['Rounding', '+$0.0100'],
  ]);
  const withUnchanged = render([['A', 5, 1], ['B', 1.002, 1], ['C', 1, 1]]);
  assert.deepEqual(driverBodyRows(withUnchanged).map((row) => [row.name, row.amount]), [
    ['A', '+$4.00'],
    ['1 other model', '+$0.0020'],
    ['Rounding', '−$0.0020'],
  ]);
}

function driverRepro2() {
  const { render } = spendHarness();
  const html = render([['A', 10.002, 9.996]]);
  const rows = driverBodyRows(html);
  assert.deepEqual(rows.map((row) => [row.name, row.amount]), [['A', '+$0.0060']]);
}

function driverStatuses(html) {
  return [...html.matchAll(/class="drivers__tool">([^<]+)</g)].map((match) => match[1]);
}

function spendDriverUsageStatus() {
  const { render } = spendHarness();
  assert.deepEqual(driverStatuses(render([['A', 0, 2, 100, 100], ['B', 2, 0, 100, 100]])), ['Codex', 'Codex']);
  assert.deepEqual(driverStatuses(render([['A', 2, 0, 100, 0], ['B', 0, 2, 0, 100]])),
    ['Codex, new this period', 'Codex, not used this period']);
}

function spendDriverCallsWithoutTokens() {
  const { render } = spendHarness();
  assert.deepEqual(driverStatuses(render([['A', 2, 0, 100, 0, 1, 1]])), ['Codex']);
  assert.deepEqual(driverStatuses(render([['A', 0, 2, 0, 100, 1, 1]])), ['Codex']);
}

function sharedSpendDrivers() {
  const { render } = spendHarness();
  const html = render([['Vanished', 0, 3, undefined, 120, 0, 2, 'all'],
    ['New', 2, 0, 80, undefined, 2, 0, 'all']]);
  assert.deepEqual(driverStatuses(html), ['Multiple tools, not used this period', 'Multiple tools, new this period']);
}

function meterHarness(responses) {
  let textStore = new WeakMap();
  function matchSelector(node, selector) {
    if (selector.startsWith('.')) return node.classList.contains(selector.slice(1));
    return false;
  }
  function makeEl(tag = 'div', fields = {}) {
    const handlers = {};
    const attributes = {};
    const classes = new Set();
    const el = {
      tagName: tag.toUpperCase(),
      id: '',
      hidden: false,
      title: '',
      style: {},
      dataset: {},
      children: [],
      attributes,
      get className() {
        return [...classes].join(' ');
      },
      set className(val) {
        classes.clear();
        String(val || '').split(/\s+/).filter(Boolean).forEach((c) => classes.add(c));
      },
      get textContent() {
        const own = textStore.get(this) || '';
        return own + this.children.map((c) => c.textContent).join('');
      },
      set textContent(val) {
        this.children = [];
        textStore.set(this, val == null ? '' : String(val));
      },
      append(...nodes) {
        for (const n of nodes) this.children.push(n);
      },
      appendChild(node) {
        this.children.push(node);
        return node;
      },
      replaceChildren(...nodes) {
        this.children = [...nodes];
        textStore.set(this, '');
      },
      querySelector(sel) {
        for (const child of this.children) {
          if (matchSelector(child, sel)) return child;
          const found = child.querySelector(sel);
          if (found) return found;
        }
        return null;
      },
      querySelectorAll(sel) {
        const out = [];
        for (const child of this.children) {
          if (matchSelector(child, sel)) out.push(child);
          out.push(...child.querySelectorAll(sel));
        }
        return out;
      },
      closest() { return null; },
      contains() { return false; },
      hasAttribute(name) { return name in attributes; },
      getAttribute(name) { return attributes[name]; },
      setAttribute(name, value) { attributes[name] = String(value); },
      removeAttribute(name) { delete attributes[name]; },
      addEventListener(type, fn) { (handlers[type] ||= []).push(fn); },
      fire(type, event = {}) { (handlers[type] || []).forEach((fn) => fn(event)); },
      focus() {},
      classList: {
        add(name) { classes.add(name); },
        remove(name) { classes.delete(name); },
        contains(name) { return classes.has(name); },
        toggle(name, add) {
          if (add === undefined ? !classes.has(name) : add) classes.add(name);
          else classes.delete(name);
        },
      },
      ...fields,
    };
    return el;
  }

  const radios = ['all', 'claude-code'].map((tool, i) => makeEl('button', {
    attributes: { 'data-tool': tool, 'aria-checked': i === 0 ? 'true' : 'false' },
    getAttribute(name) { return this.attributes[name]; },
    setAttribute(name, value) { this.attributes[name] = String(value); },
  }));
  const mounts = {
    'tool-filter': makeEl('div', { querySelectorAll: (sel) => sel === '[role="radio"]' ? radios : [] }),
    'time-range-select': makeEl('select', {
      value: 'month',
      options: [
        { value: 'month', textContent: 'This month' },
        { value: '7d', textContent: 'Past 7 days' },
        { value: 'today', textContent: 'Today' },
      ],
    }),
    'meter-label': makeEl('p'),
    'odo-total-cost': makeEl('div'),
    'meter-split': makeEl('div', { hidden: true }),
    'card-spend-subtext': makeEl('div'),
    'store-health-banner': makeEl('div', { hidden: true }),
    'unpriced-summary-banner': makeEl('div', { hidden: true }),
    'readout-burn': makeEl('span'),
    'readout-tokens': makeEl('span'),
    'readout-rate': makeEl('span'),
    'readout-calls': makeEl('span'),
    'card-burn-subtext': makeEl('dd'),
    'card-tokens-subtext': makeEl('dd'),
    'card-rate-subtext': makeEl('dd'),
    'card-calls-subtext': makeEl('dd'),
  };

  const odometerCalls = [];
  class RollingOdometer {
    boot(val) { odometerCalls.push(['boot', val]); }
    update(val) { odometerCalls.push(['update', val]); }
  }

  let reqIndex = 0;
  const requests = [];
  const window = {
    scrollY: 0,
    matchMedia: () => ({ matches: false, addEventListener() {} }),
    addEventListener() {},
    DashboardApi: {
      async requestUsage(tool, timeRange, isUserInitiated) {
        requests.push({ tool, timeRange, isUserInitiated });
        const next = responses[reqIndex++];
        return { status: 'ok', data: next };
      },
      async fetchPricing() { return {}; },
      updatePricingStatus() {},
    },
    DashboardAnalytics: { updateAnalytics() {} },
    DashboardTables: { renderModelLedger() {}, renderModelTable() {}, renderSessionsTable() {} },
    DashboardCharts: { updateCharts() {} },
  };
  const document = {
    readyState: 'complete',
    documentElement: makeEl('html'),
    body: makeEl('body'),
    addEventListener() {},
    dispatchEvent() {},
    getElementById: (id) => mounts[id] || null,
    querySelectorAll: () => [],
    createElement: (tag) => makeEl(tag),
  };
  const context = vm.createContext({
    window, document, console, Date, Promise, URLSearchParams,
    setTimeout, clearTimeout, RollingOdometer,
    CustomEvent: class CustomEvent { constructor(type) { this.type = type; } },
  });
  for (const name of ['utils', 'dashboard']) {
    vm.runInContext(fs.readFileSync(`${jsDir}/${name}.js`, 'utf8'), context);
  }

  async function flush() {
    for (let i = 0; i < 8; i += 1) await Promise.resolve();
    await new Promise((resolve) => setImmediate(resolve));
  }

  return {
    mounts, radios, requests, odometerCalls, flush,
    async selectTool(index) {
      radios[index].fire('click');
      await flush();
    },
    async selectRange(value) {
      mounts['time-range-select'].value = value;
      mounts['time-range-select'].fire('change', { target: { value } });
      await flush();
    },
    split() { return mounts['meter-split']; },
    noteLines() { return mounts['card-spend-subtext'].children.map((p) => p.textContent); },
  };
}

async function meterSplitFilterRefreshes() {
  const h = meterHarness([
    {
      summary: {
        total_tokens: 1000000,
        cached_input: 500000,
        cache_write: 100000,
        uncached_input: 300000,
        output: 100000,
        reasoning_output: 40000,
        cost_cached_usd: 1.00,
        cost_complete: true,
        unpriced_model_count: 0,
        call_count: 10,
        session_count: 2,
        cost_split_usd: { cache_read: 0.25, cache_write: 0.15, input: 0.40, output: 0.20 },
      },
    },
    {
      summary: {
        total_tokens: 2500,
        cached_input: 0,
        cache_write: 2000,
        uncached_input: 0,
        output: 500,
        cost_cached_usd: 0.01,
        cost_complete: true,
        unpriced_model_count: 0,
        call_count: 2,
        session_count: 1,
        cost_split_usd: { cache_read: 0, cache_write: 0.004, input: 0, output: 0.006 },
      },
    },
    {
      summary: {
        total_tokens: 0,
        cached_input: 0,
        cache_write: 0,
        uncached_input: 0,
        output: 0,
        cost_cached_usd: 0,
        cost_complete: true,
        unpriced_model_count: 0,
        call_count: 0,
        session_count: 0,
      },
    },
  ]);
  await h.flush();

  assert.deepEqual(h.odometerCalls[0], ['boot', 1]);
  const split = h.split();
  assert.equal(split.hidden, false);

  const bars = split.querySelector('.split__bars');
  assert.ok(bars, 'bars container exists');
  assert.equal(bars.getAttribute('aria-hidden'), 'true');
  assert.equal(bars.getAttribute('tabindex'), undefined);

  const tokSegs = split.querySelector('.split__track--tokens').children;
  assert.deepEqual(tokSegs.map((s) => s.className), [
    'split__seg split__seg--tok-read',
    'split__seg split__seg--tok-write',
    'split__seg split__seg--tok-input',
    'split__seg split__seg--tok-output',
  ]);
  assert.deepEqual(tokSegs.map((s) => Number(s.style.flexGrow)), [50, 10, 30, 10]);
  assert.match(tokSegs[0].title, /Cache reads.*500K.*50\.0%/);
  assert.match(tokSegs[1].title, /Cache writes.*100K.*10\.0%/);
  assert.match(tokSegs[2].title, /Input.*300K.*30\.0%/);
  assert.match(tokSegs[3].title, /Output.*100K.*10\.0%/);

  const costSegs = split.querySelector('.split__track--cost').children;
  assert.deepEqual(costSegs.map((s) => s.className), [
    'split__seg split__seg--usd-read',
    'split__seg split__seg--usd-write',
    'split__seg split__seg--usd-input',
    'split__seg split__seg--usd-output',
  ]);
  assert.deepEqual(costSegs.map((s) => Number(s.style.flexGrow)), [25, 15, 40, 20]);
  assert.match(costSegs[0].title, /Cache reads.*\$0\.25.*25\.0%/);

  const key = split.querySelector('.split-key');
  assert.equal(key.tagName, 'UL');
  assert.equal(key.getAttribute('aria-label'), 'Token and cost split');
  const items = key.querySelectorAll('.split-key__item');
  assert.equal(items.length, 4);
  assert.deepEqual(items.map((el) => el.querySelector('.split-key__name').textContent),
    ['Cache reads', 'Cache writes', 'Input', 'Output']);
  assert.deepEqual(items.map((el) => el.querySelector('.split-key__tokens').textContent),
    ['500K tokens', '100K tokens', '300K tokens', '100K tokens']);
  assert.deepEqual(items.map((el) => el.querySelector('.split-key__cost').textContent),
    ['$0.25', '$0.15', '$0.40', '$0.20']);
  assert.doesNotMatch(split.textContent, /reasoning/i);

  // Filter refresh #1: zero segments strictly omitted, legend items remain stable
  await h.selectTool(1);
  assert.deepEqual(h.odometerCalls[1], ['update', 0.01]);
  assert.equal(split.hidden, false);
  const tokSegs2 = split.querySelector('.split__track--tokens').children;
  assert.deepEqual(tokSegs2.map((s) => s.className), [
    'split__seg split__seg--tok-write',
    'split__seg split__seg--tok-output',
  ]);
  assert.deepEqual(tokSegs2.map((s) => Number(s.style.flexGrow)), [80, 20]);
  const costSegs2 = split.querySelector('.split__track--cost').children;
  assert.deepEqual(costSegs2.map((s) => s.className), [
    'split__seg split__seg--usd-write',
    'split__seg split__seg--usd-output',
  ]);
  assert.deepEqual(costSegs2.map((s) => Number(s.style.flexGrow)), [40, 60]);
  const items2 = split.querySelectorAll('.split-key__item');
  assert.deepEqual(items2.map((el) => el.querySelector('.split-key__tokens').textContent),
    ['0 tokens', '2.00K tokens', '0 tokens', '500 tokens']);
  assert.deepEqual(items2.map((el) => el.querySelector('.split-key__cost').textContent),
    ['$0.00', '$0.00', '$0.00', '$0.01']);

  // Filter refresh #2: empty period hides split and clears stale children
  await h.selectRange('7d');
  assert.equal(split.hidden, true);
  assert.equal(split.children.length, 0);
}

async function meterSplitDisplayCents() {
  const h = meterHarness([
    {
      summary: {
        cached_input: 100, cache_write: 100, uncached_input: 100, output: 0,
        cost_cached_usd: 1.00, cost_complete: true, unpriced_model_count: 0,
        cost_split_usd: { cache_read: 0.334, cache_write: 0.333, input: 0.333, output: 0 },
      },
    },
    {
      summary: {
        cached_input: 10, cache_write: 10, uncached_input: 10, output: 0,
        cost_cached_usd: 0.012, cost_complete: true, unpriced_model_count: 0,
        cost_split_usd: { cache_read: 0.004, cache_write: 0.004, input: 0.004, output: 0 },
      },
    },
    {
      summary: {
        cached_input: 10, cache_write: 10, uncached_input: 10, output: 10,
        cost_cached_usd: 1.005, cost_complete: true, unpriced_model_count: 0,
        cost_split_usd: { cache_read: 0.25125, cache_write: 0.25125, input: 0.25125, output: 0.25125 },
      },
    },
  ]);
  await h.flush();
  const costs = () => h.split().querySelectorAll('.split-key__cost').map((el) => el.textContent);
  assert.deepEqual(costs(), ['$0.34', '$0.33', '$0.33', '$0.00']);

  await h.selectTool(1);
  assert.deepEqual(costs(), ['$0.01', '$0.00', '$0.00', '$0.00']);
  const costWeights = h.split().querySelector('.split__track--cost').children.map((s) => Number(s.style.flexGrow));
  assert.equal(costWeights.length, 3);
  assert.ok(costWeights.every((weight) => Math.abs(weight - 100 / 3) < 1e-9));

  await h.selectRange('7d');
  assert.deepEqual(costs(), ['$0.26', '$0.25', '$0.25', '$0.25']);
}

async function meterSplitProviderAdjustment() {
  const h = meterHarness([
    {
      summary: {
        total_tokens: 500, uncached_input: 500, cost_cached_usd: 3,
        cost_complete: true, unpriced_model_count: 0, call_count: 1,
        cost_split_usd: { cache_read: 0, cache_write: 0, input: 5, output: 0 },
      },
    },
    {
      summary: {
        total_tokens: 500, uncached_input: 500, cost_cached_usd: -1,
        cost_complete: true, unpriced_model_count: 0, call_count: 1,
        cost_split_usd: { cache_read: 0, cache_write: 0, input: 5, output: 0 },
      },
    },
  ]);
  await h.flush();
  const costs = () => h.split().querySelectorAll('.split-key__cost').map((el) => el.textContent);
  assert.deepEqual(h.odometerCalls[0], ['boot', 3]);
  assert.deepEqual(costs(), ['$0.00', '$0.00', '$5.00', '$0.00']);
  assert.ok(h.noteLines().includes('A provider adjustment of -$2.00 can’t be attributed to token types.'));

  await h.selectTool(1);
  assert.deepEqual(h.odometerCalls[1], ['update', -1]);
  assert.deepEqual(costs(), ['$0.00', '$0.00', '$5.00', '$0.00']);
  assert.ok(h.noteLines().includes('A provider adjustment of -$6.00 can’t be attributed to token types.'));
}

async function meterSplitUnavailableAndAttribution() {
  const h = meterHarness([
    // 1. Missing cost_split_usd -> empty cost track, en-dash legend costs, no unattributed note
    {
      summary: {
        total_tokens: 500, cached_input: 200, cache_write: 0, uncached_input: 200, output: 100,
        cost_cached_usd: 1.25, cost_complete: true, unpriced_model_count: 0, call_count: 1,
      },
    },
    // 2. Unpriced ($0 attributable, cost_complete: false) -> empty cost track, en-dash legend costs
    {
      summary: {
        total_tokens: 500, cached_input: 200, cache_write: 0, uncached_input: 200, output: 100,
        cost_cached_usd: 0, cost_complete: false, unpriced_model_count: 1, call_count: 1,
        cost_split_usd: { cache_read: 0, cache_write: 0, input: 0, output: 0 },
      },
    },
    // 3. Reported-only ($2.50 reported, $0 attributable) -> empty cost track, en-dash legend costs, unattributed note
    {
      summary: {
        total_tokens: 500, cached_input: 200, cache_write: 0, uncached_input: 200, output: 100,
        cost_cached_usd: 2.50, cost_complete: true, unpriced_model_count: 0, call_count: 1,
        cost_split_usd: { cache_read: 0, cache_write: 0, input: 0, output: 0 },
      },
    },
    // 4. Legitimate free $0.00 -> empty cost track, $0.00 legend costs, no unattributed note
    {
      summary: {
        total_tokens: 500, cached_input: 200, cache_write: 0, uncached_input: 200, output: 100,
        cost_cached_usd: 0, cost_complete: true, unpriced_model_count: 0, call_count: 1,
        cost_split_usd: { cache_read: 0, cache_write: 0, input: 0, output: 0 },
      },
    },
    // 5. Partial attributable + reported-only ($2.50 reported, $1.50 attributable)
    {
      summary: {
        total_tokens: 500, cached_input: 200, cache_write: 0, uncached_input: 200, output: 100,
        cost_cached_usd: 2.50, cost_complete: true, unpriced_model_count: 0, call_count: 1,
        cost_split_usd: { cache_read: 0, cache_write: 0, input: 1.00, output: 0.50 },
      },
    },
    // 6. Store unavailable -> hidden and cleared
    {
      store: { database_exists: false, readable: false, path: '/tmp/missing.db' },
      summary: {
        total_tokens: 500, cached_input: 200, cache_write: 0, uncached_input: 200, output: 100,
        cost_cached_usd: 1.50, cost_complete: true, unpriced_model_count: 0, call_count: 1,
        cost_split_usd: { cache_read: 0.5, cache_write: 0, input: 0.5, output: 0.5 },
      },
    },
    // 7. Missing token breakdown -> hidden and cleared
    {
      summary: {
        total_tokens: 1000, cost_cached_usd: 1.50, cost_complete: true, unpriced_model_count: 0, call_count: 1,
      },
    },
  ]);
  await h.flush();
  const costTrack = () => h.split().querySelector('.split__track--cost');
  const costs = () => h.split().querySelectorAll('.split-key__cost').map((el) => el.textContent);

  // 1. Missing cost_split_usd
  assert.equal(h.split().hidden, false);
  assert.ok(costTrack().classList.contains('split__track--empty'));
  assert.equal(costTrack().children.length, 0);
  assert.deepEqual(costs(), ['–', '–', '–', '–']);
  assert.ok(!h.noteLines().includes('Some costs can’t be attributed to token types.'));

  // 2. Unpriced
  await h.selectTool(1);
  assert.ok(costTrack().classList.contains('split__track--empty'));
  assert.equal(h.mounts['unpriced-summary-banner'].children[1].textContent, '1 model lacks a usable catalog rate. Spend totals are partial. See the Models tab for details.');
  assert.deepEqual(costs(), ['–', '–', '–', '–']);
  assert.ok(h.noteLines().some((l) => l.includes('Some models have no catalog rate')));
  assert.ok(!h.noteLines().includes('Some costs can’t be attributed to token types.'));

  // 3. Reported-only
  await h.selectRange('7d');
  assert.ok(costTrack().classList.contains('split__track--empty'));
  assert.deepEqual(costs(), ['–', '–', '–', '–']);
  assert.ok(h.noteLines().includes('Some costs can’t be attributed to token types.'));

  // 4. Legitimate free $0.00
  await h.selectTool(0);
  assert.ok(costTrack().classList.contains('split__track--empty'));
  assert.deepEqual(costs(), ['$0.00', '$0.00', '$0.00', '$0.00']);
  assert.ok(!h.noteLines().includes('Some costs can’t be attributed to token types.'));

  // 5. Partial attributable + reported-only
  await h.selectRange('month');
  assert.equal(costTrack().classList.contains('split__track--empty'), false);
  assert.equal(costTrack().children.length, 2);
  assert.deepEqual(costs(), ['$0.00', '$0.00', '$1.00', '$0.50']);
  assert.ok(h.noteLines().includes('Some costs can’t be attributed to token types.'));

  // 6. Store unavailable
  await h.selectTool(1);
  assert.equal(h.split().hidden, true);
  assert.equal(h.split().children.length, 0);

  // 7. Missing token breakdown
  await h.selectRange('7d');
  assert.equal(h.split().hidden, true);
  assert.equal(h.split().children.length, 0);
}

async function unpricedWarningPlural() {
  const h = meterHarness([{ summary: { unpriced_model_count: 2, total_tokens: 1 } }]);
  await h.flush();
  assert.equal(h.mounts['unpriced-summary-banner'].children[1].textContent, '2 models lack a usable catalog rate. Spend totals are partial. See the Models tab for details.');
}

async function todayFilter() {
  const html = fs.readFileSync(`${jsDir}/../../templates/index.html`, 'utf8');
  const select = html.match(/<select id="time-range-select"[\s\S]*?<\/select>/)[0];
  assert.match(select, /<option value="month" selected>This month<\/option>/);
  assert.match(select, /<option value="today">Today<\/option>/);

  const h = meterHarness([{ summary: { total_tokens: 1 } }, { summary: { total_tokens: 2 } }]);
  await h.flush();
  assert.equal(h.requests[0].timeRange, 'month');
  assert.equal(h.mounts['meter-label'].textContent, 'API value, this month');
  await h.selectRange('today');
  assert.equal(h.requests[1].timeRange, 'today');
  assert.equal(h.mounts['meter-label'].textContent, 'API value, today');
}

Promise.resolve(({ splitModes, sharedModelLabels, sharedModelToolFocus, toolDailyFocus, sharedOtherModels, sharedSpendDrivers, haikuShare, haikuCacheBasis, spendDrivers, spendDriverRounding, spendDriverSubcentRemainder,
  spendDriverUsageStatus, spendDriverCallsWithoutTokens, legacyModelShares, modelSplitOmitsZeroShares, modelSplitNamesUnknownTools,
  receiptToolSplit, driverSignRegression, driverRemainderSignRegression, driverRoundingRow, driverUnattributedRow,
  driverRoundingInvariants, driverRepro1a, driverRepro1b, driverRepro1c, driverRepro1dBoundary, driverZeroRoundedRemainderOmitted, driverRepro2,
  meterSplitFilterRefreshes, meterSplitDisplayCents, meterSplitProviderAdjustment, meterSplitUnavailableAndAttribution, unpricedWarningPlural, todayFilter })[scenario]()).catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
"""


def _run_dashboard_harness(scenario: str, fixture: dict | None = None) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the dashboard renderer harness")
    js_dir = Path(__file__).resolve().parents[1] / "src" / "static" / "js"
    result = subprocess.run(
        [node, "-e", NODE_HARNESS, str(js_dir), scenario],
        input=json.dumps(fixture) if fixture is not None else None,
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_donut_split_modes_render_totals_and_model_groups() -> None:
    _run_dashboard_harness("splitModes")


def test_unpriced_warning_plural() -> None:
    _run_dashboard_harness("unpricedWarningPlural")


def test_haiku_readout_excludes_other_providers_and_breaks_the_sparkline() -> None:
    _run_dashboard_harness("haikuShare")


def test_haiku_cache_toggle_updates_daily_and_total_share_and_persists() -> None:
    _run_dashboard_harness("haikuCacheBasis")


def test_spend_drivers_render_statuses_and_reconcile_visible_amounts() -> None:
    _run_dashboard_harness("spendDrivers")


def test_spend_drivers_reconcile_to_displayed_period_costs() -> None:
    _run_dashboard_harness("spendDriverRounding")


def test_spend_drivers_show_combined_subcent_changes_in_remainder() -> None:
    _run_dashboard_harness("spendDriverSubcentRemainder")


def test_spend_drivers_base_new_and_vanished_labels_on_usage() -> None:
    _run_dashboard_harness("spendDriverUsageStatus")


def test_spend_drivers_count_calls_without_tokens_as_usage() -> None:
    _run_dashboard_harness("spendDriverCallsWithoutTokens")


def test_shared_model_legend_and_tooltip_label_the_breakdown() -> None:
    _run_dashboard_harness("sharedModelLabels")


def test_shared_model_tool_focus_and_tool_splits_use_each_tools_share() -> None:
    _run_dashboard_harness("sharedModelToolFocus")


def test_shared_models_in_the_other_bucket_keep_their_tool_shares() -> None:
    _run_dashboard_harness("sharedOtherModels")


def test_spend_drivers_label_vanished_and_current_shared_models() -> None:
    _run_dashboard_harness("sharedSpendDrivers")


def _write_daily_usage(tool: str, model: str, day: str, tokens: int) -> None:
    timestamp = datetime.fromisoformat(f"{day}T12:00:00+00:00")
    usage = TokenUsage(input_tokens=tokens, total_tokens=tokens)
    session_id = f"{day}-{tool}-{model}"
    write_usage_sessions(tool, [UsageSession(
        id=session_id,
        tool=tool,
        model=model,
        created_at=timestamp,
        activity_at=timestamp,
        usage=usage,
        call_count=1,
        events=[UsageEvent(
            timestamp=timestamp, model=model, usage=usage, event_id=session_id,
            cost=CostEstimate(reported_usd=tokens / 100, source="reported"),
        )],
    )])


@pytest.fixture
def fixed_usage_clock(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            current = datetime(2026, 10, 1, 12, tzinfo=timezone.utc)
            return current.astimezone(tz) if tz is not None else current.replace(tzinfo=None)

    monkeypatch.setattr(aggregator, "datetime", Clock)
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")


def test_linked_tool_focus_shows_shared_and_single_tool_usage(fixed_usage_clock) -> None:
    day = "2026-09-30"
    _write_daily_usage("claude-code", "claude-sonnet-5-5", day, 20)
    _write_daily_usage("antigravity", "claude-sonnet-5-5", day, 100)
    _write_daily_usage("claude-code", "claude-haiku-4-5", day, 30)
    _write_daily_usage("codex", "gpt-6-luna", day, 200)

    payload = aggregator.get_tool_usage(include_sessions=False)
    _run_dashboard_harness("toolDailyFocus", {
        "payload": payload, "dailyDate": day, "expectedDaily": [50, 2, 0.5],
        "heatmapDate": day, "expectedHeatmap": [50, 2, 0.5], "checkModel": True,
    })


def test_linked_tool_heatmap_uses_history_outside_selected_range(fixed_usage_clock) -> None:
    historical, recent = "2026-09-20", "2026-09-30"
    _write_daily_usage("claude-code", "claude-sonnet-5-5", historical, 20)
    _write_daily_usage("antigravity", "claude-sonnet-5-5", historical, 100)
    _write_daily_usage("claude-code", "claude-sonnet-5-5", recent, 10)

    payload = aggregator.get_tool_usage(time_range="7d", include_sessions=False)
    assert [model["tool"] for model in payload["models"]] == ["claude-code"]
    _run_dashboard_harness("toolDailyFocus", {
        "payload": payload, "dailyDate": recent, "expectedDaily": [10, 1, 0.1],
        "heatmapDate": historical, "expectedHeatmap": [20, 1, 0.2],
    })


@pytest.mark.parametrize("scenario", [
    "driverSignRegression",
    "driverRemainderSignRegression",
    "driverRoundingRow",
    "driverUnattributedRow",
    "driverRoundingInvariants",
    "driverRepro1a",
    "driverRepro1b",
    "driverRepro1c",
    "driverRepro1dBoundary",
    "driverZeroRoundedRemainderOmitted",
    "driverRepro2",
    "legacyModelShares",
    "modelSplitOmitsZeroShares",
    "modelSplitNamesUnknownTools",
    "receiptToolSplit",
])
def test_shared_usage_followup_regressions(scenario: str) -> None:
    _run_dashboard_harness(scenario)


@pytest.mark.parametrize("scenario", [
    "meterSplitFilterRefreshes",
    "meterSplitDisplayCents",
    "meterSplitProviderAdjustment",
    "meterSplitUnavailableAndAttribution",
])
def test_meter_token_and_cost_split_bars(scenario: str) -> None:
    _run_dashboard_harness(scenario)


def test_today_filter_selection() -> None:
    _run_dashboard_harness("todayFilter")
