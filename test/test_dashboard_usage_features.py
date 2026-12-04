"""Exercise dashboard renderers through their public entry points in Node."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


NODE_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const [jsDir, scenario] = process.argv.slice(1);

function chartHarness(initialMode, { spark = false, basis } = {}) {
  const mounts = {};
  const tasks = [];
  const drawn = [];
  const stored = new Map([['aiud.splitMode', initialMode], ['aiud.haikuShareCache', basis]]);
  function element(fields = {}) {
    const handlers = {};
    const attributes = {};
    const classes = new Set();
    return {
      dataset: {}, children: [], isConnected: true, innerHTML: '', textContent: '',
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
  mounts['chart-cost-by-tool'] = element({ parentElement: frame, closest: () => frame });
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
    constructor(canvas, config) { Object.assign(this, { canvas, config, data: config.data }); }
    stop() {}
    update(mode) { drawn.push({ labels: [...this.data.labels], values: [...this.data.datasets[0].data], mode }); }
  }
  const window = {
    innerWidth: 1000, innerHeight: 800, console,
    localStorage: { getItem: (key) => stored.get(key), setItem: (key, value) => stored.set(key, value) },
    matchMedia() { return { matches: true }; }, addEventListener() {},
    requestIdleCallback(callback) { tasks.push(callback); },
  };
  const document = {
    readyState: 'complete', documentElement: {}, addEventListener() {},
    getElementById: (id) => mounts[id] || null, createElement: () => element(),
  };
  const context = vm.createContext({
    window, document, Chart,
    console: { error(...args) { throw new Error(args.join(' ')); } },
    getComputedStyle() { return { getPropertyValue() { return '#fff'; } }; },
  });
  for (const name of ['utils', 'charts']) vm.runInContext(fs.readFileSync(`${jsDir}/${name}.js`, 'utf8'), context);
  return {
    ...window, mounts, frame, buttons, basisButtons, stored, drawn,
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
  const render = (rows) => {
    const current = rows.reduce((sum, row) => sum + row[1], 0);
    const previous = rows.reduce((sum, row) => sum + row[2], 0);
    const previousModels = [];
    ctx.models = [];
    for (const row of rows) {
      const [model, now, before, nowTokens = now ? 100 : undefined, beforeTokens = before ? 100 : undefined,
        nowCalls, beforeCalls] = row;
      const identity = { key: `codex|${model}`, model, tool: 'codex' };
      if (nowTokens !== undefined) ctx.models.push({ ...identity, est_cost_cached_usd: now, total_tokens: nowTokens, call_count: nowCalls });
      if (beforeTokens !== undefined) previousModels.push({ ...identity, cost_cached_usd: before, total_tokens: beforeTokens, call_count: beforeCalls });
    }
    window.DashboardAnalytics.updateAnalytics({ comparison: {
      label: 'previous 30 days', current: { cost_cached_usd: current },
      previous: { cost_cached_usd: previous, models: previousModels },
      delta: { cost_cached_usd: Number((current - previous).toFixed(6)) },
    } }, {}, ctx);
    return ctx.driversContent.innerHTML || '';
  };
  return { ctx, render, analytics: window.DashboardAnalytics };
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
    assert.equal(delta, displayedCostUnits(current[1]) - displayedCostUnits(before[1]));
    const footer = html.split('<tfoot>')[1];
    assert.ok(footer.includes(current[1]) && footer.includes(before[1]));
  }
  checkTotal(markup);
  checkTotal(render(fixture.slice(0, 6)));
  checkTotal(render([['A', 2.001, 0], ['B', 0.005, 0], ['C', 0, 2.004]]));
  assert.match(render([['A', 1.004, 1]]), /Spend by model didn't change\./);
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
  assert.equal(changes.pop(), '+$0.0100');
  assert.equal(changes.reduce((sum, amount) => sum + displayedCostUnits(amount), 0), 100);

  // The displayed difference can cross $1 and still need four decimal places.
  assert.deepEqual(driverChanges(render([['A', 2.5, 0.1234]])), ['+$2.3766', '+$2.3766']);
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

({ splitModes, haikuShare, haikuCacheBasis, spendDrivers, spendDriverRounding, spendDriverSubcentRemainder,
  spendDriverUsageStatus, spendDriverCallsWithoutTokens })[scenario]();
"""


def _run_dashboard_harness(scenario: str) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the dashboard renderer harness")
    js_dir = Path(__file__).resolve().parents[1] / "src" / "static" / "js"
    result = subprocess.run(
        [node, "-e", NODE_HARNESS, str(js_dir), scenario], capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_donut_split_modes_render_totals_and_model_groups() -> None:
    _run_dashboard_harness("splitModes")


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
