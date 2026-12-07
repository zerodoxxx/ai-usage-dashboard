"""Verify the dashboard defaults to dark mode regardless of OS color scheme."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
INDEX_HTML = ROOT / "src" / "templates" / "index.html"
CSS_DIR = ROOT / "src" / "static" / "css"
JS_DIR = ROOT / "src" / "static" / "js"


NODE_THEME_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const [indexHtmlPath, odometerPath, dashboardPath] = process.argv.slice(1);
const indexHtml = fs.readFileSync(indexHtmlPath, 'utf8');
const match = indexHtml.match(/<script>\s*\/\*[\s\S]*?<\/script>/);
assert.ok(match, 'Expected inline theme boot script in index.html');
const bootScript = match[0].replace(/^<script>/, '').replace(/<\/script>$/, '');

function runBootScript({ stored = null, throwOnStorage = false } = {}) {
  const attrs = {};
  const sandbox = {
    document: {
      documentElement: {
        setAttribute(k, v) { attrs[k] = String(v); },
        getAttribute(k) { return attrs[k] ?? null; },
      },
    },
    localStorage: {
      getItem(key) {
        if (throwOnStorage) throw new Error('storage blocked');
        return key === 'aiud.theme' ? stored : null;
      },
    },
  };
  vm.runInNewContext(bootScript, sandbox, { filename: 'index-boot.js' });
  return attrs['data-theme'];
}

assert.equal(runBootScript({ stored: null }), 'dark', 'fresh launch must default to dark');
assert.equal(runBootScript({ stored: 'unexpected' }), 'dark', 'invalid stored value must default to dark');
assert.equal(runBootScript({ throwOnStorage: true }), 'dark', 'blocked storage must default to dark');
assert.equal(runBootScript({ stored: 'dark' }), 'dark');
assert.equal(runBootScript({ stored: 'light' }), 'light');

// Exercise odometer.js under an OS reporting light mode (prefers-color-scheme: dark -> false).
function makeOdometerHarness(initialTheme = null) {
  const docAttrs = {};
  if (initialTheme !== null) docAttrs['data-theme'] = initialTheme;
  const listeners = new Map();
  const classes = new Set();
  const elAttrs = {};
  const el = {
    innerHTML: '',
    style: {},
    classList: {
      toggle(cls, force) {
        if (force === undefined) {
          if (classes.has(cls)) classes.delete(cls);
          else classes.add(cls);
        } else if (force) {
          classes.add(cls);
        } else {
          classes.delete(cls);
        }
      },
      contains(cls) { return classes.has(cls); },
    },
    setAttribute(k, v) { elAttrs[k] = String(v); },
    getAttribute(k) { return elAttrs[k] ?? null; },
    appendChild() {},
    querySelectorAll() { return []; },
  };
  const makeNode = () => ({
    className: '',
    textContent: '',
    innerHTML: '',
    style: {},
    classList: { add() {}, remove() {}, toggle() {} },
    setAttribute() {},
    addEventListener() {},
    appendChild() {},
    querySelectorAll(sel) {
      return sel === '.nixie__num' ? Array.from({ length: 10 }, () => makeNode()) : [];
    },
    querySelector() { return makeNode(); },
  });
  const doc = {
    documentElement: {
      getAttribute(k) { return docAttrs[k] ?? null; },
      setAttribute(k, v) { docAttrs[k] = String(v); },
    },
    createElement: () => makeNode(),
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatchEvent(evt) {
      for (const fn of listeners.get(evt.type) || []) fn(evt);
    },
  };
  const globalListeners = new Map();
  const sandbox = {
    document: doc,
    CustomEvent: class { constructor(type) { this.type = type; } },
    performance: { now: () => 0 },
    matchMedia: () => ({ matches: false, addEventListener() {}, addListener() {} }),
    addEventListener(type, fn) {
      if (!globalListeners.has(type)) globalListeners.set(type, []);
      globalListeners.get(type).push(fn);
    },
    requestAnimationFrame: () => 1,
    cancelAnimationFrame() {},
    setTimeout,
    clearTimeout,
  };
  sandbox.window = sandbox;
  vm.runInNewContext(fs.readFileSync(odometerPath, 'utf8'), sandbox, { filename: 'odometer.js' });
  const odo = new sandbox.RollingOdometer({ element: el, decimals: 2 });
  return { odo, el, doc, docAttrs };
}

{
  const { el, doc } = makeOdometerHarness(null);
  assert.equal(el.classList.contains('register--nixie'), true, 'odometer must enable Nixie by default even when OS is light');
  doc.documentElement.setAttribute('data-theme', 'light');
  doc.dispatchEvent({ type: 'themechange' });
  assert.equal(el.classList.contains('register--nixie'), false, 'odometer must switch off Nixie when toggled to light');
  doc.documentElement.setAttribute('data-theme', 'dark');
  doc.dispatchEvent({ type: 'themechange' });
  assert.equal(el.classList.contains('register--nixie'), true, 'odometer must switch Nixie back on for dark');
}

// Exercise dashboard.js theme toggle with OS reporting light mode.
{
  const docAttrs = {};
  const storage = new Map();
  const docListeners = new Map();
  const toggleListeners = [];
  const toggleAttrs = {};
  const toggleBtn = {
    title: '',
    setAttribute(k, v) { toggleAttrs[k] = String(v); },
    getAttribute(k) { return toggleAttrs[k] ?? null; },
    addEventListener(type, fn) {
      if (type === 'click') toggleListeners.push(fn);
    },
  };
  const makeStubEl = () => ({
    hidden: false,
    disabled: false,
    value: '',
    textContent: '',
    title: '',
    classList: { add() {}, remove() {}, toggle() {} },
    setAttribute() {},
    getAttribute() { return null; },
    addEventListener() {},
    querySelectorAll() { return []; },
    querySelector() { return null; },
    appendChild() {},
  });
  const byId = {
    'theme-toggle': toggleBtn,
    'time-range-select': { ...makeStubEl(), value: 'month', options: [{ value: 'month', textContent: 'This month' }] },
    'auto-refresh-toggle': { ...makeStubEl(), checked: false },
    'refresh-interval': { ...makeStubEl(), value: '600000' },
  };
  const sandbox = {
    document: {
      readyState: 'loading',
      documentElement: {
        getAttribute(k) { return docAttrs[k] ?? null; },
        setAttribute(k, v) { docAttrs[k] = String(v); },
      },
      getElementById(id) { return byId[id] || makeStubEl(); },
      querySelector() { return null; },
      querySelectorAll() { return []; },
      addEventListener(type, fn) {
        if (!docListeners.has(type)) docListeners.set(type, []);
        docListeners.get(type).push(fn);
      },
      dispatchEvent(evt) {
        for (const fn of docListeners.get(evt.type) || []) fn(evt);
      },
    },
    localStorage: {
      getItem(k) { return storage.has(k) ? storage.get(k) : null; },
      setItem(k, v) { storage.set(k, String(v)); },
    },
    matchMedia: () => ({ matches: false, addEventListener() {}, addListener() {} }),
    CustomEvent: class { constructor(type) { this.type = type; } },
    Intl,
    setTimeout,
    clearTimeout,
    AbortController,
    URLSearchParams,
    DashboardAPI: {
      fetchUsageStage1: () => new Promise(() => {}),
      fetchUsageStage2: () => new Promise(() => {}),
      fetchSessions: () => new Promise(() => {}),
      abortUsageRequests() {},
      abortSessionRequests() {},
    },
    DashboardTables: {
      init() {},
      updateTopSessions() {},
      updateModels() {},
      updateSessions() {},
      setSessionsError() {},
    },
    DashboardAnalytics: { init() {}, updateAnalytics() {}, updateComparison() {}, updateDrivers() {} },
    DashboardCharts: { init() {}, updateCharts() {}, updateHeatmap() {} },
    DashboardUtils: {
      fmtCost: (v) => `$${Number(v || 0).toFixed(2)}`,
      fmtTokens: (v) => String(v || 0),
      fmtCompactNumber: (v) => String(v || 0),
      showToast() {},
    },
    RollingOdometer: class { update() {} },
    requestAnimationFrame: () => 1,
    cancelAnimationFrame() {},
    requestIdleCallback: () => 1,
    cancelIdleCallback() {},
  };
  sandbox.window = sandbox;
  vm.runInNewContext(fs.readFileSync(dashboardPath, 'utf8'), sandbox, { filename: 'dashboard.js' });
  for (const fn of docListeners.get('DOMContentLoaded') || []) fn();

  assert.equal(toggleBtn.getAttribute('aria-label'), 'Switch to light theme');
  assert.equal(toggleBtn.title, 'Switch to light theme');
  assert.equal(toggleListeners.length, 1);

  let themeChanges = 0;
  sandbox.document.addEventListener('themechange', () => { themeChanges += 1; });

  toggleListeners[0]();
  assert.equal(docAttrs['data-theme'], 'light');
  assert.equal(storage.get('aiud.theme'), 'light');
  assert.equal(toggleBtn.getAttribute('aria-label'), 'Switch to dark theme');
  assert.equal(themeChanges, 1);

  toggleListeners[0]();
  assert.equal(docAttrs['data-theme'], 'dark');
  assert.equal(storage.get('aiud.theme'), 'dark');
  assert.equal(toggleBtn.getAttribute('aria-label'), 'Switch to light theme');
  assert.equal(themeChanges, 2);
}
"""


def test_index_html_defaults_to_dark_theme() -> None:
    html = INDEX_HTML.read_text(encoding="utf-8")
    assert '<html lang="en" data-theme="dark">' in html
    assert '<meta name="color-scheme" content="dark light">' in html
    assert 'aria-label="Switch to light theme"' in html


def test_css_defaults_to_dark_without_prefers_color_scheme() -> None:
    dashboard_css = (CSS_DIR / "dashboard.css").read_text(encoding="utf-8")
    assert re.search(r":root\s*\{\s*color-scheme:\s*dark;", dashboard_css)
    assert ":root[data-theme=\"light\"]" in dashboard_css

    for name in ("dashboard.css", "charts.css", "register.css", "receipt.css"):
        css = (CSS_DIR / name).read_text(encoding="utf-8")
        assert "prefers-color-scheme" not in css, f"{name} must not depend on OS prefers-color-scheme"


def test_js_theme_boot_and_toggle_default_to_dark() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node executable not available")
    proc = subprocess.run(
        [
            node,
            "-e",
            NODE_THEME_HARNESS,
            str(INDEX_HTML),
            str(JS_DIR / "odometer.js"),
            str(JS_DIR / "dashboard.js"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
