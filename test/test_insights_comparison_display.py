"""Tests for Insights period comparison, estimate coverage, and capture chip CSS."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
JS_DIR = ROOT / "src" / "static" / "js"
CSS_PATH = ROOT / "src" / "static" / "css" / "dashboard.css"


NODE_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const jsDir = process.argv[1];

function makeElement(tag = 'div') {
  const attrs = {};
  const el = {
    tagName: tag.toUpperCase(),
    className: '',
    textContent: '',
    innerHTML: '',
    hidden: false,
    dataset: {},
    children: [],
    parentElement: null,
    ownerDocument: null,
    setAttribute(name, value) { attrs[name] = String(value); },
    getAttribute(name) { return attrs[name]; },
    removeAttribute(name) { delete attrs[name]; },
    appendChild(child) {
      child.parentElement = this;
      child.ownerDocument = this.ownerDocument;
      this.children.push(child);
      return child;
    },
    querySelector(selector) {
      if (selector === '[data-role="estimate-coverage"]') {
        return this.children.find((child) => (
          child.dataset?.role === 'estimate-coverage'
          || child.getAttribute?.('data-role') === 'estimate-coverage'
        )) || null;
      }
      return null;
    },
  };
  return el;
}

function createHarness() {
  const document = {
    createElement(tag) {
      const el = makeElement(tag);
      el.ownerDocument = document;
      return el;
    },
  };
  const window = {};
  const context = vm.createContext({ window, document });
  for (const name of ['utils', 'analytics']) {
    vm.runInContext(fs.readFileSync(`${jsDir}/${name}.js`, 'utf8'), context);
  }
  const panelMeta = makeElement('div');
  panelMeta.ownerDocument = document;
  const badge = document.createElement('span');
  panelMeta.appendChild(badge);

  const ctx = {
    analyticsWindowBadge: badge,
    analyticsCallCount: makeElement('dd'),
    analyticsActiveDays: makeElement('dd'),
    analyticsAvgCost: makeElement('dd'),
    analyticsAvgTokens: makeElement('dd'),
    analyticsMonthlyProjection: makeElement('dd'),
    analyticsProjectionBasis: makeElement('dd'),
    analyticsPeakDayCost: makeElement('dd'),
    analyticsPeakDayDetail: makeElement('dd'),
    topSessionsTableBody: makeElement('tbody'),
    comparisonSubtitle: makeElement('p'),
    comparisonContent: makeElement('div'),
    driversSubtitle: makeElement('p'),
    driversContent: makeElement('div'),
    models: [],
    selectedRangeLabel: 'Past 7 days',
  };
  return { analytics: window.DashboardAnalytics, ctx, panelMeta };
}

// 1. Populated comparison with explicit date ranges, 5 metrics, deltas, and spend drivers
{
  const { analytics, ctx, panelMeta } = createHarness();
  ctx.models = [
    { key: 'codex|gpt-5', tool: 'codex', model: 'gpt-5', est_cost_cached_usd: 15, total_tokens: 50000, call_count: 10 },
  ];
  analytics.updateAnalytics(
    {
      comparison: {
        label: 'previous 7 days',
        current: {
          start_date: '2026-10-01',
          end_date: '2026-10-07',
          total_tokens: 50000,
          cost_cached_usd: 15.0,
          call_count: 10,
          session_count: 5,
          cost_per_session_usd: 3.0,
        },
        previous: {
          start_date: '2026-09-24',
          end_date: '2026-09-30',
          total_tokens: 25000,
          cost_cached_usd: 10.0,
          call_count: 8,
          session_count: 4,
          cost_per_session_usd: 2.5,
          models: [
            { key: 'codex|gpt-5', tool: 'codex', model: 'gpt-5', cost_cached_usd: 10.0, total_tokens: 25000, call_count: 8 },
          ],
        },
        delta: {
          total_tokens: 25000,
          cost_cached_usd: 5.0,
          call_count: 2,
          session_count: 1,
          cost_per_session_usd: 0.5,
        },
        change_pct: {
          total_tokens: 100.0,
          cost_cached_usd: 50.0,
          call_count: 25.0,
          session_count: 25.0,
          cost_per_session_usd: 20.0,
        },
      },
    },
    {
      call_count: 10,
      estimate_coverage: {
        estimated_tokens: 12500,
        total_tokens: 50000,
        estimated_pct: 25.0,
        unknown_tokens: 1500,
      },
    },
    ctx,
  );

  assert.equal(
    ctx.comparisonSubtitle.textContent,
    'Oct 1 – Oct 7 compared with the previous 7 days (Sep 24 – Sep 30)',
  );
  const html = ctx.comparisonContent.innerHTML;
  assert.match(html, /Current<span class="comparison__range">Oct 1 – Oct 7<\/span>/);
  assert.match(html, /Previous<span class="comparison__range">Sep 24 – Sep 30<\/span>/);
  assert.match(html, /Est\. cost<\/th>\s*<td class="cell-num">\$15\.00<\/td>\s*<td class="cell-num cell-muted">\$10\.00<\/td>/);
  assert.match(html, /\+\$5\.00<\/span><span class="comparison__pct">\+50\.0%<\/span>/);
  assert.match(html, /Tokens<\/th>[\s\S]*?\+25\.0K<\/span><span class="comparison__pct">\+100\.0%<\/span>/);
  assert.match(html, /Sessions<\/th>[\s\S]*?<td class="cell-num">5<\/td>[\s\S]*?<td class="cell-num cell-muted">4<\/td>[\s\S]*?\+1<\/span><span class="comparison__pct">\+25\.0%<\/span>/);
  assert.match(html, /Cost \/ session<\/th>[\s\S]*?<td class="cell-num">\$3\.00<\/td>[\s\S]*?<td class="cell-num cell-muted">\$2\.50<\/td>[\s\S]*?\+\$0\.50<\/span><span class="comparison__pct">\+20\.0%<\/span>/);
  assert.match(html, /API calls<\/th>[\s\S]*?<td class="cell-num">10<\/td>[\s\S]*?<td class="cell-num cell-muted">8<\/td>[\s\S]*?\+2<\/span><span class="comparison__pct">\+25\.0%<\/span>/);
  assert.doesNotMatch(html, /No usage recorded in the previous period/);
  assert.match(ctx.driversContent.innerHTML, /gpt-5/);

  const coverageBadge = panelMeta.querySelector('[data-role="estimate-coverage"]');
  assert.ok(coverageBadge);
  assert.equal(coverageBadge.hidden, false);
  assert.equal(coverageBadge.textContent, '25% estimated tokens · 1.5K unknown');
  assert.equal(
    coverageBadge.getAttribute('title'),
    '12,500 estimated / 50,000 total tokens (1,500 unknown)',
  );
}

// 2. Zero previous baseline: no misleading $0.00 cost/session or fake % change
{
  const { analytics, ctx } = createHarness();
  analytics.updateComparison(
    {
      comparison: {
        label: 'previous 7 days',
        current: {
          start_date: '2025-12-28',
          end_date: '2026-01-03',
          total_tokens: 1000,
          cost_cached_usd: 1.5,
          call_count: 2,
          session_count: 1,
          cost_per_session_usd: 1.5,
        },
        previous: {
          start_date: '2025-12-21',
          end_date: '2025-12-27',
          total_tokens: 0,
          cost_cached_usd: 0,
          call_count: 0,
          session_count: 0,
          cost_per_session_usd: null,
          models: [],
        },
        delta: {
          total_tokens: 1000,
          cost_cached_usd: 1.5,
          call_count: 2,
          session_count: 1,
          cost_per_session_usd: null,
        },
        change_pct: {
          total_tokens: null,
          cost_cached_usd: null,
          call_count: null,
          session_count: null,
          cost_per_session_usd: null,
        },
      },
    },
    ctx,
  );

  const html = ctx.comparisonContent.innerHTML;
  assert.match(html, /Dec 28, 2025 – Jan 3, 2026/);
  assert.match(html, /Dec 21 – Dec 27/);
  assert.match(html, /Cost \/ session<\/th>\s*<td class="cell-num">\$1\.50<\/td>\s*<td class="cell-num cell-muted">–<\/td>\s*<td class="cell-num comparison-neutral"><span class="comparison__pct">n\/a<\/span><\/td>/);
  assert.match(html, /No usage recorded in the previous period\./);
}

// 3. Estimate coverage surfaced even without comparison (e.g. All time), and empty/legacy fallback
{
  const { analytics, ctx, panelMeta } = createHarness();
  analytics.updateAnalytics(
    { comparison: null },
    {
      call_count: 4,
      estimate_coverage: {
        estimated_tokens: 333,
        total_tokens: 1000,
        estimated_pct: 33.33,
        unknown_tokens: 0,
      },
    },
    ctx,
  );

  const coverageBadge = panelMeta.querySelector('[data-role="estimate-coverage"]');
  assert.equal(coverageBadge.hidden, false);
  assert.equal(coverageBadge.textContent, '33.3% estimated tokens');
  assert.match(ctx.comparisonContent.innerHTML, /No comparison available for this range\./);

  // Deferred comparison update must not clobber estimate coverage
  analytics.updateComparison(
    {
      comparison: {
        label: 'previous 30 days',
        current: { cost_cached_usd: 4.0, total_tokens: 100, call_count: 1 },
        previous: { cost_cached_usd: 2.0, total_tokens: 50, call_count: 1, models: [] },
        change_pct: { cost_cached_usd: 100.0, total_tokens: 100.0, call_count: 0.0 },
      },
    },
    ctx,
  );
  assert.equal(coverageBadge.textContent, '33.3% estimated tokens');
  assert.doesNotMatch(ctx.comparisonContent.innerHTML, /Sessions|Cost \/ session/);

  // Empty estimate_coverage (0 tokens) vs missing estimate_coverage (legacy)
  analytics.updateAnalytics(
    { comparison: null },
    {
      call_count: 0,
      estimate_coverage: {
        estimated_tokens: 0,
        total_tokens: 0,
        estimated_pct: null,
        unknown_tokens: 0,
      },
    },
    ctx,
  );
  assert.equal(coverageBadge.hidden, false);
  assert.equal(coverageBadge.textContent, 'Estimate coverage: n/a');

  analytics.updateAnalytics({ comparison: null }, { call_count: 0 }, ctx);
  assert.equal(coverageBadge.hidden, true);
  assert.equal(coverageBadge.textContent, '');
}

// 4. Rolling presets use adjacent elapsed-window labels, not overlapping inclusive date spans;
//    calendar month and custom ranges keep their dates
{
  const rolling = (basis, label) => ({
    projection_basis: basis,
    comparison: {
      label,
      current: { start_date: '2026-10-01', end_date: '2026-10-07', total_tokens: 20, cost_cached_usd: 2, call_count: 2, session_count: 1 },
      previous: { start_date: '2026-09-30', end_date: '2026-10-01', total_tokens: 10, cost_cached_usd: 1, call_count: 1, session_count: 1, models: [] },
      delta: { total_tokens: 10, cost_cached_usd: 1, call_count: 1, session_count: 0 },
      change_pct: { total_tokens: 100, cost_cached_usd: 100, call_count: 100, session_count: 0 },
    },
  });
  for (const [basis, label, last, prior] of [
    ['7d_run_rate', 'previous 7 days', 'Last 7 days', 'Prior 7 days'],
    ['24h_run_rate', 'previous 24 hours', 'Last 24 hours', 'Prior 24 hours'],
    ['30d_run_rate', 'previous 30 days', 'Last 30 days', 'Prior 30 days'],
  ]) {
    const { analytics, ctx } = createHarness();
    analytics.updateComparison(rolling(basis, label), ctx);
    const html = ctx.comparisonContent.innerHTML;
    assert.equal(ctx.comparisonSubtitle.textContent, `${last} vs ${prior}`);
    assert.equal(ctx.driversSubtitle.textContent, `Change in estimated cost by model: ${last} vs ${prior}`);
    assert.match(html, new RegExp(`<th scope="col" class="cell-right">${last}</th>`));
    assert.match(html, new RegExp(`<th scope="col" class="cell-right">${prior}</th>`));
    assert.match(html, new RegExp(`<caption class="visually-hidden">${last} compared with ${prior}</caption>`));
    assert.doesNotMatch(html, /comparison__range/);
    assert.doesNotMatch(html, /Oct 1|Sep 30/);
    assert.doesNotMatch(ctx.comparisonSubtitle.textContent, /Oct|Sep|previous/);
  }

  // Calendar month and custom keep dates and the server label (custom 7d must not look rolling)
  for (const [basis, label] of [['current_month_run_rate', 'previous calendar month to date'], ['custom_run_rate', 'previous 7 days']]) {
    const { analytics, ctx } = createHarness();
    analytics.updateComparison(rolling(basis, label), ctx);
    assert.equal(ctx.comparisonSubtitle.textContent, `Oct 1 – Oct 7 compared with the ${label} (Sep 30 – Oct 1)`);
    assert.match(ctx.comparisonContent.innerHTML, /Current<span class="comparison__range">Oct 1 – Oct 7<\/span>/);
    assert.match(ctx.comparisonContent.innerHTML, /Previous<span class="comparison__range">Sep 30 – Oct 1<\/span>/);
    assert.equal(ctx.driversSubtitle.textContent, `Change in estimated cost by model, compared with the ${label}`);
  }
}
"""


def test_insights_comparison_and_estimate_coverage_display() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the dashboard renderer harness")
    result = subprocess.run(
        [node, "-e", NODE_HARNESS, str(JS_DIR)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_capture_status_css_replaces_stale_with_neutral_inactive() -> None:
    css = CSS_PATH.read_text(encoding="utf-8")
    assert ".is-stale" not in css
    assert ".capture-status__chip.is-inactive" in css
    inactive_block = css.split(".capture-status__chip.is-inactive", 1)[1].split("}", 1)[0]
    assert "--warn-bg" not in inactive_block
