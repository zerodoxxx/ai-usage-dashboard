"""Dashboard display semantics for provider capture health."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


NODE_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const dashboardPath = process.argv[1];
const source = fs.readFileSync(dashboardPath, 'utf8');
const start = source.indexOf('  function updateStoreHealth(store) {');
const end = source.indexOf('\n  function projectionSubtext(', start);
assert.ok(start >= 0 && end > start, 'health renderer section should exist');
const healthFunction = source.slice(start, end);

function render(store) {
  const chips = [];
  const captureStatus = {
    children: [], hidden: false,
    replaceChildren() { this.children = []; },
    appendChild(chip) { this.children.push(chip); },
  };
  const banner = { hidden: true, textContent: '' };
  const elements = { captureStatus, storeHealthBanner: banner };
  const document = { createElement() {
    return { className: '', title: '', children: [], appendChild(child) { this.children.push(child); } };
  }};
  const window = { DashboardUtils: {
    toolDotHtml: (provider) => `<i>${provider}</i>`,
    toolLabel: (provider) => ({ codex: 'Codex' }[provider] || provider),
    relativeTime(timestamp, now) {
      if (!timestamp) return 'time unavailable';
      const days = Math.floor((now - Date.parse(timestamp)) / 86400000);
      return `${days} day${days === 1 ? '' : 's'} ago`;
    },
  }};
  const FixedDate = { now: () => Date.parse('2026-12-12T00:00:00Z'), parse: (value) => Date.parse(value) };
  const context = vm.createContext({ window, document, Date: FixedDate, elements, input: store });
  vm.runInContext(`${healthFunction}\nupdateStoreHealth(input);`, context);
  return { chips: captureStatus.children.map((chip) => ({ className: chip.className, title: chip.title, text: chip.children.at(-1)?.textContent })), hidden: captureStatus.hidden, banner };
}

const recent = render({ database_exists: true, readable: true, providers: { codex: { sessions: 1, last_write_at: '2026-12-11T00:00:00Z' } } });
assert.equal(recent.chips[0].text, 'Codex 1 day ago');
assert.equal(recent.chips[0].className, 'capture-status__chip');

const old = render({ database_exists: true, readable: true, providers: { codex: { sessions: 1, last_write_at: '2026-12-01T00:00:00Z' } } });
assert.equal(old.chips[0].text, 'Codex: last recorded 11 days ago');
assert.equal(old.chips[0].className, 'capture-status__chip is-inactive');
assert.equal(old.chips[0].title, '2026-12-01T00:00:00Z');

const noData = render({ database_exists: true, readable: true, providers: { codex: { sessions: 1, last_write_at: null } } });
assert.equal(noData.chips[0].text, 'Codex: capture status unknown');
assert.equal(noData.chips[0].className, 'capture-status__chip is-unknown');

const failed = render({ database_exists: true, readable: false, error: 'permission denied', path: '/tmp/usage.db', providers: {} });
assert.equal(failed.chips.length, 0);
assert.equal(failed.banner.hidden, false);
assert.match(failed.banner.textContent, /permission denied/);
"""


def test_capture_health_display_distinguishes_inactivity_unknown_and_failures() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the dashboard renderer harness")
    dashboard = Path(__file__).resolve().parents[1] / "src" / "static" / "js" / "dashboard.js"
    result = subprocess.run(
        [node, "-e", NODE_HARNESS, str(dashboard)],
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
