"""Loading animations settle when the first amount arrives."""

import subprocess
from pathlib import Path


def test_loading_animation():
    root = Path(__file__).resolve().parents[1]
    source = (root / "test/test_theme_default.py").read_text()
    harness = source.split("function makeOdometerHarness", 1)[1].split("\n{\n  const { el, doc }", 1)[0]
    harness = harness.replace("    className: '',", "    children: Array(10).fill({}), animate() { return { cancel() {} }; }, removeChild() { this.children.pop(); },\n    className: '',")
    harness = harness.replace("      toggle(cls, force) {", "      add(cls) { classes.add(cls); }, remove(cls) { classes.delete(cls); },\n      toggle(cls, force) {")
    harness = harness.replace("initialTheme = null)", "initialTheme = null, reduced = false)")
    harness = harness.replace("matchMedia: () => ({ matches: false", "matchMedia: () => ({ matches: reduced")
    harness = harness.replace("  const sandbox = {\n    document: doc,", "  let active = true; let onActivity;\n  const sandbox = {\n    PageActivity: { isActive: () => active, onChange(fn) { onActivity = fn; } },\n    document: doc,")
    harness = harness.replace("return { odo, el, doc, docAttrs };", "return { odo, el, doc, docAttrs, activity(value) { active = value; onActivity(value); } };")
    script = """
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const odometerPath = process.argv[1];
function makeOdometerHarness""" + harness + """
for (const theme of ['dark', 'light']) {
  const { odo, el } = makeOdometerHarness(theme);
  odo.startLoading();
  assert.equal(el.getAttribute('aria-label'), 'Loading API value');
  odo.startLoading();
  odo.update(0, true);
  assert.equal(el.getAttribute('aria-label'), '$0.00'.replace('$', ''));
  odo.startLoading();
  odo.update(12.34, true);
  assert.equal(el.getAttribute('aria-label'), '12.34');
  odo.startLoading();
  odo.stopLoading();
  assert.equal(el.getAttribute('aria-label'), '12.34');
}
const reduced = makeOdometerHarness('dark', true);
reduced.odo.startLoading();
assert.equal(reduced.el.getAttribute('aria-label'), 'Loading API value');
reduced.odo.update(0, true);
assert.equal(reduced.el.getAttribute('aria-label'), '0.00');
const switched = makeOdometerHarness('dark');
switched.odo.startLoading();
switched.doc.documentElement.setAttribute('data-theme', 'light');
switched.doc.dispatchEvent({ type: 'themechange' });
assert.equal(switched.el.getAttribute('aria-label'), 'Loading API value');
assert.equal(switched.odo._boot.loading, true);
switched.activity(false);
assert.equal(switched.el.getAttribute('aria-label'), 'Loading API value');
switched.activity(true);
assert.equal(switched.odo._boot.loading, true);
switched.activity(false);
switched.odo.update(12.34, true);
switched.activity(true);
assert.equal(switched.el.getAttribute('aria-label'), '12.34');
assert.equal(switched.odo._boot, null);
"""
    subprocess.run(["node", "-e", script, str(root / "src/static/js/odometer.js")], check=True)
