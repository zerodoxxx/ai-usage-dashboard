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

function chartHarness(initialMode) {
  const mounts = {};
  const tasks = [];
  const drawn = [];
  const stored = new Map([['aiud.splitMode', initialMode]]);
  function element(fields = {}) {
    const handlers = {};
    const attributes = {};
    const classes = new Set();
    return {
      dataset: {}, children: [], isConnected: true, innerHTML: '', textContent: '',
      hasAttribute(name) { return name in attributes; },
      getAttribute(name) { return attributes[name]; },
      setAttribute(name, value) { attributes[name] = value; },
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
  for (const id of ['donut-title', 'donut-subtitle', 'tool-donut-center', 'tool-donut-legend']) mounts[id] = element();
  mounts['split-mode'] = element({ querySelectorAll: () => buttons, contains: (node) => buttons.includes(node) });
  mounts['chart-cost-by-tool'] = element({ parentElement: frame, closest: () => frame });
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
    ...window, mounts, frame, buttons, stored, drawn,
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

({ splitModes })[scenario]();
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
