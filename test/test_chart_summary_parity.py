"""Keep the cost-by-tool donut and linked tool focus identical for summary and full payloads."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


NODE_PARITY_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const [chartsPath, linkedPath, scenario] = process.argv.slice(1);
const chartsSource = fs.readFileSync(chartsPath, 'utf8');
const sparklinesSource = fs.readFileSync(require('node:path').join(require('node:path').dirname(chartsPath), 'sparklines.js'), 'utf8');
const linkedSource = fs.readFileSync(linkedPath, 'utf8');

// Arrays built inside a vm context carry another realm's prototype, so compare plain copies.
function plain(value) {
  return JSON.parse(JSON.stringify(value));
}

function loadCharts() {
  const window = {
    innerWidth: 1000,
    innerHeight: 800,
    matchMedia() { return { matches: true }; },
    addEventListener() {},
    requestAnimationFrame() {},
    setTimeout() {},
  };
  const document = {
    readyState: 'loading',
    documentElement: {},
    addEventListener() {},
    getElementById() { return null; },
  };
  const context = { window, document, console, getComputedStyle() { return { getPropertyValue() { return '#fff'; } }; } };
  vm.runInNewContext(sparklinesSource, context, { filename: 'sparklines.js' });
  vm.runInNewContext(chartsSource, context, { filename: 'charts.js' });
  return window.DashboardCharts;
}

function loadLinked() {
  const handlers = {};
  const focusCalls = [];
  const window = {
    DashboardUtils: { toolLabel: (tool) => tool },
    DashboardCharts: { setFocus(value) { focusCalls.push(value); } },
    setTimeout() { return 0; },
    clearTimeout() {},
  };
  const document = {
    addEventListener(type, handler) { (handlers[type] ||= []).push(handler); },
    querySelectorAll() { return []; },
  };
  vm.runInNewContext(linkedSource, {
    window, document, performance: { now() { return 0; } },
  }, { filename: 'linked.js' });
  return {
    api: window.DashboardLinked,
    focusCalls,
    enterTool(tool) {
      handlers['dashboard:tool-focus'].forEach((handler) => handler({ detail: { tool, interaction: 'enter' } }));
    },
  };
}

const sessions = [
  { tool: 'codex', provider: 'openai', cost_cached_usd: 1.25 },
  { tool: 'claude-code', provider: 'anthropic', cost_cached_usd: 2.5 },
  { tool: 'codex', provider: 'openai', cost_cached_usd: 0.75 },
  { tool: 'antigravity', provider: 'google', cost_cached_usd: 0.5 },
  { tool: 'gemini', provider: 'google', cost_cached_usd: 0 },
  { tool: '', provider: 'anthropic', cost_cached_usd: 1 },
];
// Grouped by (tool, provider) and ordered by last occurrence in the session rows.
const summary = {
  tool_costs: [
    { tool: 'claude-code', provider: 'anthropic', cost_cached_usd: 2.5 },
    { tool: 'codex', provider: 'openai', cost_cached_usd: 2 },
    { tool: 'antigravity', provider: 'google', cost_cached_usd: 0.5 },
    { tool: 'gemini', provider: 'google', cost_cached_usd: 0 },
    { tool: '', provider: 'anthropic', cost_cached_usd: 1 },
  ],
};

// Records every setFocus call so a missing refresh or a dropped focus shows up in the trace.
function focusTrace(payload, emptied) {
  const linked = loadLinked();
  linked.api.update(payload, {});
  linked.enterTool('codex');
  linked.api.update(payload, {});
  linked.enterTool('gemini');
  linked.api.update(emptied, {});
  return linked.focusCalls.map((value) => (value ? [value.tool, value.label] : null));
}

const scenarios = {
  parity() {
    const charts = loadCharts();
    const fromFull = plain(charts._test.aggregateCostByTool({ sessions }));
    assert.deepEqual(fromFull, [
      { key: 'claude', tool: 'claude-code', name: 'Claude Code', cost: 3.5 },
      { key: 'codex', tool: 'codex', name: 'Codex', cost: 2 },
      { key: 'agy', tool: 'gemini', name: 'Antigravity', cost: 0.5 },
    ]);
    assert.deepEqual(plain(charts._test.aggregateCostByTool(summary)), fromFull);

    const fullTrace = focusTrace({ sessions }, { sessions: [] });
    assert.ok(fullTrace.some((entry) => entry && entry[0] === 'codex'));
    assert.deepEqual(focusTrace(summary, { tool_costs: [] }), fullTrace);
  },
  empty() {
    const charts = loadCharts();
    assert.notDeepEqual(plain(charts._test.aggregateCostByTool(summary)), []);
    assert.deepEqual(plain(charts._test.aggregateCostByTool({ tool_costs: [] })), []);
    // An empty summary list must not fall back to the sessions in the same payload.
    assert.deepEqual(plain(charts._test.aggregateCostByTool({ sessions, tool_costs: [] })), []);
    assert.equal(focusTrace(summary, { tool_costs: [] }).at(-1), null);
  },
};

scenarios[scenario]();
"""


def _run_parity_harness(scenario: str) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the chart summary harness")

    js_dir = Path(__file__).resolve().parents[1] / "src" / "static" / "js"
    result = subprocess.run(
        [
            node, "-e", NODE_PARITY_HARNESS,
            str(js_dir / "charts.js"), str(js_dir / "linked.js"), scenario,
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_summary_donut_and_tool_focus_match_full_payload() -> None:
    _run_parity_harness("parity")


def test_empty_tool_costs_clears_donut_and_tool_focus() -> None:
    _run_parity_harness("empty")
