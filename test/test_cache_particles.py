"""Check cache and daily spend particle landing points independently of WebGL support."""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node.js")
def test_cache_particle_targets():
    charts = Path(__file__).parents[1] / "src/static/js/charts.js"
    subprocess.run(["node", "-e", r"""
const assert = require('node:assert/strict');
const source = require('node:fs').readFileSync(process.argv[1], 'utf8');
const sample = new Function(source.slice(source.indexOf('const CACHE_GAP_DAYS'),
  source.indexOf('function lineParticles(')) + 'return particleVertices;')();
const points = Array.from({length: 25}, (_, i) =>
  ({x: i * 10, y: 240 - i * 10, skip: ![0, 7, 15, 16, 24].includes(i)}));
const vertices = sample(points, 240, 7);
assert.ok(vertices.length);
const targets = [];
for (let i = 0; i < vertices.length; i += 8) {
  const [x, y] = vertices.slice(i, i + 2);
  assert.ok(x < 70 || (x >= 150 && x < 160), 'long gaps and isolated points stay empty');
  assert.ok(Math.abs(x + y - 240) < 1e-6, 'every particle lands on the line');
  targets.push(x);
}
assert.ok(targets.some(x => x > 60 && x < 70), 'seven-day bridge');
assert.ok(targets.some(x => x >= 150), 'restart after gap');
assert.deepEqual(sample([], 100), []);
assert.deepEqual(sample([points[0]], 100), []);
// Daily spend follows the cubic, not the chord between adjacent values.
const curve = sample([{x: 0, y: 0, cp2x: 8, cp2y: 0}, {x: 24, y: 80, cp1x: 16, cp1y: 0}], 100);
assert.ok(Math.abs(curve[15 * 8] - 12) < 1e-6);
assert.ok(Math.abs(curve[15 * 8 + 1] - 10) < 1e-6);
assert.deepEqual(sample([{x: 0, y: 1}, {skip: true}, {x: 20, y: 2}], 100), []);
const dense = Array.from({length: 20000}, (_, i) => ({x: i / 4, y: 2}));
assert.ok(sample(dense, 5000).length <= 1000 * 8);
""", str(charts)], check=True)
