"""Exercise the chart scheduler with deterministic browser callbacks in Node."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


NODE_CHART_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1], 'utf8');

function makeHarness({ initiallyActive = true, nativeIdle = true } = {}) {
  let active = initiallyActive;
  let onActivity;
  let intersectionObserver;
  const idle = [];
  const frames = [];
  const timers = [];
  const draws = [];
  const mounts = {};
  const targets = {};
  const errors = [];

  for (const id of ['chart-daily', 'chart-hourly-activity']) {
    const panel = { hidden: false };
    const target = targets[id] = {
      panel,
      isConnected: true,
      inViewport: false,
      closest(selector) { return selector === '[hidden]' && panel.hidden ? panel : null; },
      getBoundingClientRect() {
        const top = this.inViewport ? 0 : 900;
        return { top, bottom: top + 200, left: 0, right: 400, width: 400, height: 200 };
      },
      querySelector() { return null; },
      classList: { add() {}, remove() {} },
    };
    mounts[id] = {
      id,
      isConnected: true,
      parentElement: target,
      closest(selector) { return selector.startsWith('section') ? target : null; },
      hasAttribute() { return true; },
      setAttribute() {},
    };
  }

  class IntersectionObserver {
    constructor(callback) {
      assert.equal(intersectionObserver, undefined);
      this.callback = callback;
      this.targets = new Set();
      intersectionObserver = this;
    }
    observe(target) { this.targets.add(target); }
  }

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
    update(mode) {
      const { datasets, labels } = this.data;
      draws.push({
        id: this.canvas.id, labels: [...labels], cost: datasets[2].data[0],
        focusCost: datasets[5]?.data[0], mode,
      });
    }
  }

  const window = {
    innerWidth: 1000,
    innerHeight: 800,
    matchMedia() { return { matches: true }; },
    addEventListener() {},
    PageActivity: {
      isActive() { return active; },
      onChange(callback) { onActivity = callback; },
    },
    requestAnimationFrame(callback) { frames.push(callback); },
    setTimeout(callback, delay) {
      assert.equal(delay, 0);
      timers.push(callback);
    },
  };
  if (nativeIdle) window.requestIdleCallback = (callback, { timeout }) => {
    assert.equal(timeout, 250);
    idle.push(callback);
  };
  const document = {
    readyState: 'complete',
    documentElement: {},
    addEventListener() {},
    getElementById(id) { return mounts[id] || null; },
  };
  vm.runInNewContext(source, {
    window, document, Chart, IntersectionObserver,
    console: { error(...args) { errors.push(args.map(String).join(' ')); } },
    getComputedStyle() { return { getPropertyValue() { return '#fff'; } }; },
  }, { filename: 'charts.js' });

  assert.equal(intersectionObserver.targets.size, 2);
  return {
    charts: window.DashboardCharts, draws, idle, frames, timers, errors, targets,
    setActive(value, notify = true) {
      active = value;
      if (notify) onActivity(value);
    },
    intersect(entries) {
      intersectionObserver.callback(Object.entries(entries).map(([id, isIntersecting]) => {
        const target = targets[id];
        target.inViewport = isIntersecting;
        return { target, isIntersecting };
      }));
    },
    drawOne() {
      assert.equal(idle.length, 1);
      idle.shift()();
      assert.deepEqual(errors, []);
    },
  };
}

const daily = 'chart-daily';
const hourly = 'chart-hourly-activity';
function row(date, cost_cached_usd) {
  return { date, cost_cached_usd, total_tokens: 10, call_count: 1 };
}
function payload(date, cost) {
  return { timeline: [row(date, cost)], hourly_timeline: [{ ...row(date, cost), hour: 0 }] };
}
const first = payload('2025-01-01', 1);
const second = payload('2025-01-02', 2);
const third = payload('2025-01-03', 3);

function latestVisible() {
  const h = makeHarness();
  h.charts.updateCharts(first, { boot: true });
  h.intersect({ [daily]: true, [hourly]: false });
  h.charts.updateCharts(second, { boot: false });
  h.charts.setFocus({ label: 'First focus', timeline: [row('2025-01-02', 4)] });
  h.charts.setFocus({ label: 'Latest focus', timeline: [row('2025-01-02', 5)] });
  assert.deepEqual(h.draws, []);
  h.drawOne();
  assert.deepEqual(h.draws, [{
    id: daily, labels: ['2025-01-02'], cost: 2, focusCost: 5, mode: undefined,
  }]);
  assert.equal(h.idle.length, 0);

  h.charts.updateCharts(third, { boot: false });
  h.charts.setFocus({ label: 'Refreshed focus', timeline: [row('2025-01-03', 6)] });
  h.intersect({ [hourly]: true });
  h.drawOne();
  assert.deepEqual(h.draws.map(({ id }) => id), [daily, daily]);
  assert.deepEqual(h.draws[1].labels, ['2025-01-03']);
  assert.equal(h.draws[1].focusCost, 6);
  h.targets[hourly].inViewport = false; // Scroll out before the observer delivers a new entry.
  h.drawOne();
  assert.equal(h.draws.length, 2);
  h.intersect({ [hourly]: false });
  h.intersect({ [hourly]: true });
  h.drawOne();
  assert.equal(h.draws[2].id, hourly);
  assert.equal(h.draws[2].cost, 3);
  assert.equal(h.draws[2].mode, 'none');
  assert.equal(h.idle.length, 0);
}

function inactiveOrHidden() {
  const h = makeHarness();
  h.charts.updateCharts(first, { boot: true });
  h.intersect({ [daily]: true, [hourly]: true });
  h.setActive(false, false); // PageActivity changes before its event is delivered.
  h.drawOne();
  assert.deepEqual(h.draws, []);
  h.charts.updateCharts(second, { boot: false });
  assert.equal(h.idle.length, 0);
  h.targets[hourly].panel.hidden = true;
  h.setActive(true);
  h.drawOne();
  h.drawOne(); // The queued observer state still says the hidden panel intersects.
  assert.equal(h.draws.length, 1);
  assert.equal(h.draws[0].cost, 2);
  assert.equal(h.draws[0].mode, 'none');
  h.intersect({ [hourly]: false });
  h.targets[hourly].panel.hidden = false;
  h.intersect({ [hourly]: true });
  h.drawOne();
  assert.equal(h.draws[1].id, hourly);
  assert.equal(h.draws[1].cost, 2);
  assert.equal(h.draws[1].mode, 'none');

  const boot = makeHarness({ initiallyActive: false });
  boot.intersect({ [daily]: true, [hourly]: false });
  boot.charts.updateCharts(first, { boot: true });
  boot.drawOne();
  assert.equal(boot.draws[0].id, daily);
  assert.equal(boot.draws[0].mode, 'none');
  boot.charts.updateCharts(second, { boot: false });
  boot.intersect({ [hourly]: true });
  assert.equal(boot.idle.length, 0);

  const fallback = makeHarness({ nativeIdle: false });
  fallback.intersect({ [daily]: true, [hourly]: false });
  fallback.charts.updateCharts(first, { boot: true });
  assert.equal(fallback.draws.length, 0);
  assert.equal(fallback.frames.length, 1);
  fallback.frames.shift()();
  assert.equal(fallback.draws.length, 0);
  assert.equal(fallback.timers.length, 1);
  fallback.timers.shift()();
  assert.deepEqual(fallback.errors, []);
  assert.equal(fallback.draws[0].id, daily);
}

({ latestVisible, inactiveOrHidden })[process.argv[2]]();
"""


def _run_chart_harness(scenario: str) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the chart scheduling harness")

    charts_path = Path(__file__).resolve().parents[1] / "src" / "static" / "js" / "charts.js"
    result = subprocess.run(
        [node, "-e", NODE_CHART_HARNESS, str(charts_path), scenario],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_charts_draw_latest_visible_payload() -> None:
    _run_chart_harness("latestVisible")


def test_charts_wait_while_inactive_or_hidden() -> None:
    _run_chart_harness("inactiveOrHidden")
