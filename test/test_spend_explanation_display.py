"""Tests for What moved spend factor explanation and projection labels."""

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
  return {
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

function parseSignedDollarCents(text) {
  const match = /^([+−-])?\$([\d,]+(?:\.\d+)?)$/.exec(text.trim());
  assert.ok(match, `Unexpected currency text: ${text}`);
  const sign = (match[1] === '−' || match[1] === '-') ? -1 : 1;
  return sign * Math.round(Number(match[2].replace(/,/g, '')) * 100);
}

// 1. Positive and negative contributions, meaningful direction, method & catalog notes, preserved model table
{
  const { analytics, ctx } = createHarness();
  ctx.models = [
    { key: 'codex|gpt-5', tool: 'codex', model: 'gpt-5', est_cost_cached_usd: 15, total_tokens: 50000, call_count: 10 },
  ];
  analytics.updateComparison(
    {
      comparison: {
        label: 'previous 7 days',
        current: { cost_cached_usd: 15.0, total_tokens: 50000, call_count: 10 },
        previous: {
          cost_cached_usd: 10.0,
          total_tokens: 25000,
          call_count: 8,
          models: [
            { key: 'codex|gpt-5', tool: 'codex', model: 'gpt-5', cost_cached_usd: 10.0, total_tokens: 25000, call_count: 8 },
          ],
        },
        delta: { cost_cached_usd: 5.0 },
        change_pct: { cost_cached_usd: 50.0 },
        decomposition: {
          components: {
            sessions: 4.5,
            calls_per_session: 1.5,
            tokens_per_call: 0.5,
            model_mix: 0.25,
            token_composition: 0,
            caching: -1.75,
            rate_tier: 0,
            other: 0,
          },
          cost_complete: true,
        },
      },
    },
    ctx,
  );

  const html = ctx.driversContent.innerHTML;
  assert.match(html, /data-role="spend-explanation"/);
  assert.match(html, /Sessions[\s\S]*?drivers__bar--increase[\s\S]*?\+\$4\.50/);
  assert.match(html, /Caching[\s\S]*?drivers__bar--decrease[\s\S]*?−\$1\.75/);
  assert.doesNotMatch(html, /Token mix/);
  assert.match(html, /attribution/i);
  assert.match(html, /not causal/i);
  assert.match(html, /current catalog/i);
  assert.match(html, /reported amounts/i);
  assert.match(html, /historical rates/i);
  assert.doesNotMatch(html, /drivers__warning/);
  // Existing per-model breakdown preserved
  assert.match(html, /Spend change by model table/);
  assert.match(html, /gpt-5/);
}

// 2. Rounding reconciliation: displayed contributions sum to comparison.delta.cost_cached_usd to displayed cent
{
  const { analytics, ctx } = createHarness();
  ctx.models = [
    { key: 'codex|gpt-5', tool: 'codex', model: 'gpt-5', est_cost_cached_usd: 20, total_tokens: 1000, call_count: 1 },
  ];
  analytics.updateComparison(
    {
      comparison: {
        label: 'previous 7 days',
        current: { cost_cached_usd: 20.0, total_tokens: 1000, call_count: 1 },
        previous: {
          cost_cached_usd: 10.0,
          total_tokens: 500,
          call_count: 1,
          models: [
            { key: 'codex|gpt-5', tool: 'codex', model: 'gpt-5', cost_cached_usd: 10.0, total_tokens: 500, call_count: 1 },
          ],
        },
        delta: { cost_cached_usd: 10.0 },
        change_pct: { cost_cached_usd: 100.0 },
        decomposition: {
          components: {
            sessions: 3.334,
            calls_per_session: 3.334,
            tokens_per_call: 3.332,
            model_mix: 0,
            token_composition: 0,
            caching: 0,
            rate_tier: 0,
            other: 0,
          },
          cost_complete: true,
        },
      },
    },
    ctx,
  );

  const factorTable = ctx.driversContent.innerHTML.split('Spend change by model table')[0];
  const tbody = factorTable.split('<tbody>')[1].split('</tbody>')[0];
  const amounts = [...tbody.matchAll(/class="drivers__amount[^"]*">([^<]+)</g)].map((m) => parseSignedDollarCents(m[1]));
  const totalCents = amounts.reduce((sum, cents) => sum + cents, 0);
  assert.equal(totalCents, 1000);
  assert.match(factorTable, /<tfoot>[\s\S]*?Net change[\s\S]*?\+\$10\.00/);
}

// 3. Partial pricing warning, empty decomposition, legacy fallback, and deferred update
{
  const { analytics, ctx, panelMeta } = createHarness();
  analytics.updateAnalytics(
    { comparison: null },
    {
      call_count: 2,
      estimate_coverage: { estimated_tokens: 100, total_tokens: 200, estimated_pct: 50, unknown_tokens: 0 },
    },
    ctx,
  );
  assert.match(ctx.driversContent.innerHTML, /All time has no previous period/);

  // Deferred comparison with partial pricing (cost_complete: false) and empty model change
  analytics.updateComparison(
    {
      comparison: {
        label: 'previous 7 days',
        current: { cost_cached_usd: 0, total_tokens: 100, call_count: 2 },
        previous: { cost_cached_usd: 0, total_tokens: 100, call_count: 2, models: [] },
        delta: { cost_cached_usd: 0 },
        change_pct: { cost_cached_usd: null },
        decomposition: {
          components: { sessions: 0, caching: 0 },
          cost_complete: false,
        },
      },
    },
    ctx,
  );
  assert.match(ctx.driversContent.innerHTML, /drivers__warning/);
  assert.match(ctx.driversContent.innerHTML, /Partial pricing/);
  assert.match(ctx.driversContent.innerHTML, /Spend by model didn't change\./);
  assert.equal(panelMeta.querySelector('[data-role="estimate-coverage"]').textContent, '50% estimated tokens');

  // Legacy fallback: no decomposition property at all
  analytics.updateComparison(
    {
      comparison: {
        label: 'previous 7 days',
        current: { cost_cached_usd: 0, total_tokens: 0, call_count: 0 },
        previous: { cost_cached_usd: 0, total_tokens: 0, call_count: 0, models: [] },
        delta: { cost_cached_usd: 0 },
        change_pct: { cost_cached_usd: null },
      },
    },
    ctx,
  );
  assert.doesNotMatch(ctx.driversContent.innerHTML, /data-role="spend-explanation"/);
  assert.match(ctx.driversContent.innerHTML, /Spend by model didn't change\./);
}

// 4. Projection labels & amounts for 28-day and 31-day current month vs 30-day other periods
{
  const { analytics, ctx } = createHarness();
  analytics.updateAnalytics(
    {
      projection_basis: 'current_month_run_rate',
      projection_days: 28,
      monthly_projection_usd: 84.0,
      projected_30d_usd: 90.0,
    },
    { call_count: 1 },
    ctx,
  );
  assert.equal(ctx.analyticsMonthlyProjection.textContent, '$84.00');
  assert.equal(ctx.analyticsProjectionBasis.textContent, 'Current-month daily average × 28');

  analytics.updateAnalytics(
    {
      projection_basis: 'current_month_run_rate',
      projection_days: 31,
      monthly_projection_usd: 93.0,
      projected_30d_usd: 90.0,
    },
    { call_count: 1 },
    ctx,
  );
  assert.equal(ctx.analyticsMonthlyProjection.textContent, '$93.00');
  assert.equal(ctx.analyticsProjectionBasis.textContent, 'Current-month daily average × 31');

  // Legacy current_month_run_rate without projection_days falls back to 30
  analytics.updateAnalytics(
    {
      projection_basis: 'current_month_run_rate',
      monthly_projection_usd: 90.0,
    },
    { call_count: 1 },
    ctx,
  );
  assert.equal(ctx.analyticsMonthlyProjection.textContent, '$90.00');
  assert.equal(ctx.analyticsProjectionBasis.textContent, 'Current-month daily average × 30');

  // Other periods retain 30-day projection and × 30 label
  analytics.updateAnalytics(
    {
      projection_basis: '30d_run_rate',
      projection_days: 31,
      monthly_projection_usd: 93.0,
      projected_30d_usd: 90.0,
    },
    { call_count: 1 },
    ctx,
  );
  assert.equal(ctx.analyticsMonthlyProjection.textContent, '$90.00');
  assert.equal(ctx.analyticsProjectionBasis.textContent, '30-day daily average × 30');
}

// 5. Both Net change totals agree (rounded once from comparison.delta) and rows reconcile to them
{
  const parseUnits = (text) => {
    const match = /^([+−-])?\$([\d,]+(?:\.\d+)?)$/.exec(text.trim());
    assert.ok(match, `Unexpected currency text: ${text}`);
    return (match[1] === '−' || match[1] === '-' ? -1 : 1) * Math.round(Number(match[2].replace(/,/g, '')) * 1e4);
  };
  const netOf = (tableHtml) => {
    const foot = tableHtml.split('<tfoot>')[1];
    return /Net change[\s\S]*?drivers__amount">([^<]+)</.exec(foot)[1];
  };
  const rowSum = (tableHtml) => {
    const body = tableHtml.split('<tbody>')[1].split('</tbody>')[0];
    return [...body.matchAll(/class="drivers__amount[^"]*">([^<]+)</g)]
      .reduce((sum, m) => sum + parseUnits(m[1]), 0);
  };
  const cases = [
    { name: 'half-cent boundary', cur: 3.005, prev: 2.0, delta: 1.005, parts: { sessions: 1.005 }, complete: true, expected: '+$1.01' },
    { name: 'mixed precision totals', cur: 10.006, prev: 0.996, delta: 9.01, parts: { sessions: 6.0, caching: 3.01 }, complete: true, expected: '+$9.01' },
    { name: 'negative partial', cur: 2.0, prev: 12.006, delta: -10.006, parts: { sessions: -10.006 }, complete: false, expected: '−$10.01' },
    { name: 'legacy without delta', cur: 5.006, prev: 0.5, delta: undefined, parts: null, complete: true, expected: '+$4.51' },
  ];
  for (const c of cases) {
    const { analytics, ctx } = createHarness();
    ctx.models = [
      { key: 'codex|gpt-5', tool: 'codex', model: 'gpt-5', est_cost_cached_usd: c.cur, total_tokens: 1000, call_count: 1 },
    ];
    analytics.updateComparison(
      {
        comparison: {
          label: 'previous 7 days',
          current: { cost_cached_usd: c.cur, total_tokens: 1000, call_count: 1 },
          previous: {
            cost_cached_usd: c.prev,
            total_tokens: 500,
            call_count: 1,
            models: [
              { key: 'codex|gpt-5', tool: 'codex', model: 'gpt-5', cost_cached_usd: c.prev, total_tokens: 500, call_count: 1 },
            ],
          },
          ...(c.delta === undefined ? {} : { delta: { cost_cached_usd: c.delta } }),
          ...(c.parts ? { decomposition: { components: c.parts, cost_complete: c.complete } } : {}),
        },
      },
      ctx,
    );
    const html = ctx.driversContent.innerHTML;
    const [factorHtml, modelHtml] = c.parts ? html.split('Spend change by model table') : ['', html];
    const nets = [];
    if (c.parts) nets.push(netOf(factorHtml));
    nets.push(netOf(modelHtml));
    for (const net of nets) assert.equal(net, c.expected, `${c.name}: net ${net}`);
    if (c.parts) assert.equal(rowSum(factorHtml), parseUnits(c.expected), `${c.name}: factor rows`);
    assert.equal(rowSum(modelHtml.replace(/^[\s\S]*?(?=<table)/, '')), parseUnits(c.expected), `${c.name}: model rows`);
  }
}
"""


def test_spend_explanation_and_projection_labels_display() -> None:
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


def test_spend_explanation_css_rules_present() -> None:
    css = CSS_PATH.read_text(encoding="utf-8")
    assert ".drivers__decomposition" in css
    assert ".drivers__warning" in css
    assert ".drivers__method" in css
