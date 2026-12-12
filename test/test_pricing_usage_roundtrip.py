"""Regression coverage for returning usage and its matching pricing catalog together."""

from __future__ import annotations

import functools
import json
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src import app as app_module
from src import pricing as pricing_module
from src.parsers import aggregator
from src.parsers.contracts import TokenUsage, UsageEvent, UsageSession
from src.parsers.source_registry import SourceRegistry
from src.pricing import PricingCatalog


def test_usage_response_contains_pricing_applied_during_aggregation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[object] = []
    active_catalog = {
        "gpt-6-sol": {"uncached_input": 2.0, "cached_input": 0.2, "output": 10.0},
        "__meta__": {"source": "litellm", "models": {}},
    }

    def refresh_pricing() -> None:
        events.append("refresh")

    def get_tool_usage(*args: object, **kwargs: object) -> dict[str, object]:
        events.append("aggregate")
        # Model discovery happens inside aggregation and updates pricing metadata.
        active_catalog["__meta__"]["models"] = {"gpt-6-sol": "discovered"}
        return {"tool": "all", "summary": {"cost_cached_usd": 2.0}}

    def active_pricing_payload(*, refresh: bool = True) -> dict[str, object]:
        events.append(("payload", refresh))
        return active_catalog

    monkeypatch.setattr(app_module, "refresh_pricing", refresh_pricing)
    monkeypatch.setattr(app_module, "get_tool_usage", get_tool_usage)
    monkeypatch.setattr(app_module, "active_pricing_payload", active_pricing_payload)

    response = app_module.api_usage(tool="all", time_range="all", start=None, end=None)
    payload = json.loads(response.body)

    assert events == ["refresh", "aggregate", ("payload", False)]
    assert payload["pricing"] == active_catalog
    assert payload["pricing"]["__meta__"]["models"] == {"gpt-6-sol": "discovered"}


def test_dashboard_aggregation_keeps_astra_versions_separate_and_prices_exact_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timestamp = datetime(2026, 10, 1, tzinfo=timezone.utc)
    rate_catalog = PricingCatalog()
    rate_catalog.register(
        "codex", "gpt-6-astra",
        uncached_input=2.0, cached_input=0.2, output=10.0,
        aliases=("astra",),
    )
    monkeypatch.setattr(aggregator, "PRICING_CATALOG", rate_catalog)
    monkeypatch.setattr(pricing_module, "PRICING_CATALOG", rate_catalog)

    class FixedSource:
        key = "codex"
        aliases: tuple[str, ...] = ()

        def extract_sessions(self, root=None) -> list[UsageSession]:
            return [
                UsageSession(
                    id=model,
                    tool="codex",
                    provider="codex",
                    model=model,
                    title=model,
                    created_at=timestamp,
                    activity_at=timestamp,
                    usage=TokenUsage(input_tokens=1_000, output_tokens=100),
                    events=[UsageEvent(
                        timestamp=timestamp,
                        model=model,
                        usage=TokenUsage(input_tokens=1_000, output_tokens=100),
                        event_id=model,
                    )],
                )
                for model in ("gpt-6-astra", "gpt-6.3-astra")
            ]

    result = aggregator.get_tool_usage(
        "codex", time_range="all", registry=SourceRegistry((FixedSource(),)),
    )

    rows = {row["model"]: row for row in result["models"]}
    assert set(rows) == {"gpt-6-astra", "gpt-6.3-astra"}
    assert {model: row["total_tokens"] for model, row in rows.items()} == {
        "gpt-6-astra": 1_100,
        "gpt-6.3-astra": 1_100,
    }
    assert rows["gpt-6-astra"]["pricing_status"] == "known"
    assert rows["gpt-6-astra"]["est_cost_cached_usd"] > 0
    assert rows["gpt-6.3-astra"]["pricing_status"] in {"unpriced", "unknown"}
    assert rows["gpt-6.3-astra"]["est_cost_cached_usd"] == 0.0


NODE_DASHBOARD_HARNESS = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1], 'utf8');

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

function usage(pricing, marker) {
  const data = {
    summary: {}, analytics: {}, models: [], sessions: [], timezone: 'UTC', marker,
  };
  if (pricing !== undefined) data.pricing = pricing;
  return data;
}

function makeHarness(requestUsage, pricingFallback) {
  const listeners = {};
  const button = {
    addEventListener(name, callback) { listeners[name] = callback; },
    querySelector() { return null; },
  };
  const pricingUpdates = [];
  const renderedPricing = [];
  const renderedUsage = [];
  let fetchPricingCalls = 0;
  let ready;
  const document = {
    readyState: 'loading',
    documentElement: { getAttribute() { return null; }, setAttribute() {} },
    addEventListener(name, callback) {
      if (name === 'DOMContentLoaded') ready = callback;
    },
    getElementById(id) { return id === 'refresh-btn' ? button : null; },
    querySelectorAll() { return []; },
    dispatchEvent() {},
  };
  const window = {
    DashboardApi: {
      requestUsage,
      fetchPricing: async () => {
        fetchPricingCalls += 1;
        return pricingFallback;
      },
      updatePricingStatus(_badge, meta) { pricingUpdates.push(meta); },
    },
    DashboardUtils: {
      formatUsd: String,
      formatRate: String,
      formatInt: String,
      formatCompactSig: String,
      formatDateTime: () => 'date 12:34',
      showToast() {},
    },
    DashboardAnalytics: { updateAnalytics() {} },
    DashboardTables: {
      renderModelLedger() {},
      renderModelTable(_models, options) { renderedPricing.push(options.pricingData); },
      renderSessionsTable() {},
    },
    DashboardCharts: { updateCharts(_data, ctx) { renderedUsage.push(ctx.queryKey); } },
  };
  const sandbox = {
    window, document, console,
    Date, Promise, URLSearchParams,
    setInterval, clearInterval,
  };
  vm.runInNewContext(source, sandbox, { filename: 'dashboard.js' });
  return {
    async start() { ready(); await flush(); },
    clickRefresh() { listeners.click(); },
    pricingUpdates,
    renderedPricing,
    renderedUsage,
    get fetchPricingCalls() { return fetchPricingCalls; },
  };
}

async function flush() {
  for (let i = 0; i < 8; i += 1) await Promise.resolve();
  await new Promise((resolve) => setImmediate(resolve));
}

(async () => {
  const latestPricing = {
    'gpt-6-sol': { uncached_input: 2 },
    __meta__: { source: 'litellm', revision: 'latest' },
  };
  const obsoletePricing = {
    'gpt-6-sol': { uncached_input: 99 },
    __meta__: { source: 'litellm', revision: 'obsolete' },
  };
  const first = deferred();
  let requests = 0;
  const race = makeHarness(async () => {
    requests += 1;
    return requests === 1
      ? first.promise
      : { status: 'ok', data: usage(latestPricing, 'latest') };
  }, null);
  await race.start();
  race.clickRefresh();
  await flush();
  first.resolve({ status: 'ok', data: usage(obsoletePricing, 'obsolete') });
  await flush();

  const fallbackPricing = {
    'gpt-6-sol': { uncached_input: 2 },
    __meta__: { source: 'litellm', revision: 'fallback' },
  };
  const fallback = makeHarness(
    async () => ({ status: 'ok', data: usage(undefined, 'legacy-server') }),
    fallbackPricing,
  );
  await fallback.start();

  process.stdout.write(JSON.stringify({
    raceRequestCount: requests,
    racePricingRevisions: race.pricingUpdates.map((meta) => meta.revision),
    raceRenderedRates: race.renderedPricing.map((pricing) => pricing && pricing['gpt-6-sol'].uncached_input),
    racePricingFetches: race.fetchPricingCalls,
    legacyPricingRevisions: fallback.pricingUpdates.map((meta) => meta.revision),
    legacyRenderedRates: fallback.renderedPricing.map((pricing) => pricing && pricing['gpt-6-sol'].uncached_input),
    legacyPricingFetches: fallback.fetchPricingCalls,
  }));
})();
"""


def test_dashboard_uses_embedded_pricing_with_generation_protection_and_legacy_fallback() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the dashboard integration harness")

    dashboard_path = Path(__file__).resolve().parents[1] / "src" / "static" / "js" / "dashboard.js"
    result = subprocess.run(
        [node, "-e", NODE_DASHBOARD_HARNESS, str(dashboard_path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    observed = json.loads(result.stdout)

    assert observed["raceRequestCount"] == 2
    assert observed["racePricingRevisions"] == ["latest"]
    assert observed["raceRenderedRates"] == [2]
    assert observed["racePricingFetches"] == 0
    assert observed["legacyPricingRevisions"] == ["fallback"]
    assert observed["legacyRenderedRates"] == [2]
    assert observed["legacyPricingFetches"] == 1


NODE_POLL_HARNESS = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const apiSource = fs.readFileSync(process.argv[1], 'utf8');
const dashboardSource = fs.readFileSync(process.argv[2], 'utf8');

async function flush() {
  for (let i = 0; i < 8; i += 1) await Promise.resolve();
  await new Promise((resolve) => setImmediate(resolve));
}

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

// ---- api.js: request shape and 304 handling -------------------------------
async function runApi() {
  const calls = [];
  let decoded = 0;
  const responses = [];
  const window = {};
  const sandbox = {
    window,
    URLSearchParams,
    AbortController,
    Date,
    fetch: async (url, init) => {
      calls.push({ url, headers: init.headers || null, cache: init.cache });
      return responses.shift();
    },
  };
  vm.runInNewContext(apiSource, sandbox, { filename: 'api.js' });
  const api = window.DashboardApi;
  const notModified = {
    status: 304,
    ok: false,
    headers: { get: () => '"sha256-a"' },
    text: async () => { decoded += 1; return ''; },
    json: async () => { decoded += 1; return {}; },
  };
  const okResponse = (etag, body) => ({
    status: 200,
    ok: true,
    headers: { get: (name) => (name.toLowerCase() === 'etag' ? etag : null) },
    text: async () => { decoded += 1; return body; },
  });

  responses.push(notModified);
  const poll = await api.requestUsage('all', '7d', false, {}, { allowStale: true, etag: '"sha256-a"' });
  responses.push(okResponse('"sha256-b"', '{"marker":1}'));
  const manual = await api.requestUsage('all', '7d', true);
  responses.push(okResponse(null, '{"marker":2}'));
  const legacy = await api.requestUsage('all', '7d', true, {}, {
    view: 'summary', includeWindowBounds: false,
  });
  return {
    poll, manual, legacy, decoded, calls,
  };
}

// ---- dashboard.js: validator bookkeeping ----------------------------------
async function runDashboard() {
  const BASE = Date.UTC(2026, 5, 15, 12, 0, 0);
  const realNow = Date.now.bind(Date);
  let clock = 0;
  class FakeDate extends Date {
    constructor(...args) { if (args.length) super(...args); else super(BASE + clock); }
    static now() { return BASE + clock; }
  }
  void realNow;

  const listeners = {};
  const makeElement = (id) => ({
    id,
    checked: true,
    value: '',
    options: [],
    addEventListener(name, callback) { listeners[`${id}:${name}`] = callback; },
    querySelector() { return null; },
  });
  const elementsById = {};
  for (const id of ['refresh-btn', 'time-range-select', 'auto-refresh-toggle', 'refresh-interval']) {
    elementsById[id] = makeElement(id);
  }

  let active = true;
  let activityCallback = null;
  const timers = new Map();
  let nextTimer = 1;
  const sandbox = {
    console, Promise, URLSearchParams, Intl, setInterval, clearInterval,
    Date: FakeDate,
    setTimeout(callback, delay) {
      const id = nextTimer;
      nextTimer += 1;
      timers.set(id, { callback, delay });
      return id;
    },
    clearTimeout(id) { timers.delete(id); },
  };

  const calls = [];
  const rendered = [];
  const script = [];
  const requestUsage = async (tool, timeRange, isUserInitiated, custom, options) => {
    calls.push({ tool, timeRange, isUserInitiated, options: { ...options } });
    return script.shift();
  };
  let pricingFetches = 0;
  let ready;
  const document = {
    readyState: 'loading',
    documentElement: { getAttribute() { return null; }, setAttribute() {} },
    addEventListener(name, callback) { if (name === 'DOMContentLoaded') ready = callback; },
    getElementById: (id) => elementsById[id] || null,
    querySelectorAll() { return []; },
    dispatchEvent() {},
  };
  const window = {
    PageActivity: {
      isActive: () => active,
      onChange(callback) { activityCallback = callback; return () => {}; },
    },
    DashboardApi: {
      requestUsage,
      fetchPricing: async () => { pricingFetches += 1; return {}; },
      updatePricingStatus() {},
    },
    DashboardUtils: {
      formatUsd: String, formatRate: String, formatInt: String, formatCompactSig: String,
      formatDateTime: () => 'date 12:34',
      showToast() {},
    },
    DashboardAnalytics: { updateAnalytics() {} },
    DashboardTables: { renderModelLedger() {}, renderModelTable() {}, renderSessionsTable() {} },
    DashboardCharts: { updateCharts(data) { rendered.push(data.marker); } },
  };
  Object.assign(sandbox, { window, document });
  vm.runInNewContext(dashboardSource, sandbox, { filename: 'dashboard.js' });

  const payload = (marker) => ({
    summary: {}, analytics: {}, models: [], sessions: [], timezone: 'UTC', marker, pricing: { __meta__: {} },
  });
  const ok = (marker, etag) => ({ status: 'ok', data: payload(marker), etag });
  const firePoll = async () => {
    const [id, timer] = Array.from(timers.entries()).pop();
    timers.delete(id);
    timer.callback();
    await flush();
  };
  const sent = (index) => ({
    allowStale: calls[index].options.allowStale,
    etag: calls[index].options.etag,
    isUserInitiated: calls[index].isUserInitiated,
  });
  const steps = {};

  // init: no validator yet; commits "A".
  script.push(ok('A', '"A"'));
  ready();
  await flush();
  steps.afterInit = { rendered: rendered.slice(), sent: sent(0) };
  const scheduledDelay = () => Array.from(timers.values()).at(-1)?.delay;
  steps.refreshIntervals = { initial: scheduledDelay() };
  listeners['refresh-interval:change']({ target: { value: '300000' } });
  steps.refreshIntervals.selected = scheduledDelay();
  listeners['refresh-interval:change']({ target: { value: '' } });
  steps.refreshIntervals.fallback = scheduledDelay();

  // Poll -> 304: no render, no pricing work.
  const pricingBefore = pricingFetches;
  script.push({ status: 'not-modified' });
  await firePoll();
  steps.notModified = {
    sent: sent(1),
    rendered: rendered.slice(),
    pricingFetchDelta: pricingFetches - pricingBefore,
    timerRearmed: timers.size,
  };

  // Poll -> 200 "B" renders and commits; the next poll sends it.
  script.push(ok('B', '"B"'));
  await firePoll();
  script.push({ status: 'not-modified' });
  await firePoll();
  steps.afterChange = { rendered: rendered.slice(), sent: sent(3) };

  // Manual refresh sends neither flag and commits "C".
  script.push(ok('C', '"C"'));
  listeners['refresh-btn:click']();
  await flush();
  steps.manual = { sent: sent(4), rendered: rendered.slice() };

  // A poll answered while the page is hidden is stashed, then discarded by a
  // catch-up fetch: its ETag must never be sent.
  const hidden = deferred();
  script.push(hidden.promise);
  await firePoll();
  active = false;
  hidden.resolve(ok('D', '"D"'));
  await flush();
  const renderedWhileHidden = rendered.slice();
  clock += 601000;
  script.push({ status: 'not-modified' });
  active = true;
  activityCallback(true);
  await flush();
  steps.discarded = {
    renderedWhileHidden,
    rendered: rendered.slice(),
    sent: sent(6),
  };

  // A stashed payload that is rendered on return becomes the validator.
  const hidden2 = deferred();
  script.push(hidden2.promise);
  await firePoll();
  active = false;
  hidden2.resolve(ok('E', '"E"'));
  await flush();
  active = true;
  activityCallback(true);
  await flush();
  script.push({ status: 'not-modified' });
  await firePoll();
  steps.committedAfterStash = { rendered: rendered.slice(), sent: sent(8) };

  // A filter change is a fresh request: no validator, and a response without an
  // ETag leaves nothing to send on the next poll.
  script.push(ok('F', null));
  elementsById['time-range-select'].value = '7d';
  listeners['time-range-select:change']({ target: { value: '7d' } });
  await flush();
  script.push({ status: 'not-modified' });
  await firePoll();
  steps.filter = { change: sent(9), nextPoll: sent(10), range: calls[9].timeRange };

  // After the new range commits an ETag it is sent again.
  script.push(ok('G', '"G"'));
  await firePoll();
  script.push({ status: 'not-modified' });
  await firePoll();
  steps.filterEtag = { sent: sent(12), range: calls[12].timeRange };
  steps.omitsWindowBounds = calls.every((call) => call.options.includeWindowBounds === false);
  return steps;
}

(async () => {
  process.stdout.write(JSON.stringify({ api: await runApi(), dashboard: await runDashboard() }));
})();
"""


@functools.lru_cache(maxsize=1)
def _run_poll_harness() -> dict[str, object]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the dashboard integration harness")

    js_dir = Path(__file__).resolve().parents[1] / "src" / "static" / "js"
    result = subprocess.run(
        [node, "-e", NODE_POLL_HARNESS, str(js_dir / "api.js"), str(js_dir / "dashboard.js")],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
    )
    return json.loads(result.stdout)


def test_dashboard_usage_304_skips_decode_and_render() -> None:
    observed = _run_poll_harness()
    api = observed["api"]
    dashboard = observed["dashboard"]

    # api.js: a 304 never reads the body and reports not-modified.
    assert api["poll"] == {"status": "not-modified"}
    assert api["calls"][0]["headers"] == {"If-None-Match": '"sha256-a"'}
    assert api["decoded"] == 2  # only the two 200 responses were decoded
    assert api["manual"]["etag"] == '"sha256-b"'
    assert api["legacy"]["etag"] is None

    # dashboard.js: a 304 poll renders nothing, fetches no pricing, and re-arms the timer.
    assert dashboard["afterInit"]["rendered"] == ["A"]
    assert dashboard["notModified"]["rendered"] == ["A"]
    assert dashboard["notModified"]["pricingFetchDelta"] == 0
    assert dashboard["notModified"]["timerRearmed"] == 1
    assert dashboard["refreshIntervals"] == {
        "initial": 600_000,
        "selected": 300_000,
        "fallback": 600_000,
    }


def test_dashboard_sends_poll_flag_and_only_committed_etag() -> None:
    observed = _run_poll_harness()
    api = observed["api"]
    dashboard = observed["dashboard"]

    # Request shape: no cache-busting timestamp, allow_stale only on polls, view only when not full.
    poll_url, manual_url, summary_url = (call["url"] for call in api["calls"])
    assert poll_url == "/api/usage?tool=all&time_range=7d&allow_stale=true"
    assert manual_url == "/api/usage?tool=all&time_range=7d"
    assert summary_url == (
        "/api/usage?tool=all&time_range=7d&view=summary&include_window_bounds=false"
        "&include_cost_breakdown=true"
    )
    assert dashboard["omitsWindowBounds"] is True
    assert all(call["cache"] == "no-store" for call in api["calls"])

    # init and manual refresh send no validator and no poll flag.
    assert dashboard["afterInit"]["sent"] == {"allowStale": False, "etag": None, "isUserInitiated": False}
    assert dashboard["manual"]["sent"] == {"allowStale": False, "etag": None, "isUserInitiated": True}

    # Polls send the flag and the ETag of the last committed render.
    assert dashboard["notModified"]["sent"] == {"allowStale": True, "etag": '"A"', "isUserInitiated": False}
    assert dashboard["afterChange"]["rendered"] == ["A", "B"]
    assert dashboard["afterChange"]["sent"]["etag"] == '"B"'

    # A stashed-then-discarded response is never committed; the poll falls back to "C".
    assert dashboard["discarded"]["renderedWhileHidden"] == dashboard["manual"]["rendered"]
    assert dashboard["discarded"]["rendered"] == dashboard["manual"]["rendered"]
    assert dashboard["discarded"]["sent"] == {"allowStale": True, "etag": '"C"', "isUserInitiated": False}

    # A stashed response that is rendered on return does become the validator.
    assert dashboard["committedAfterStash"]["rendered"][-1] == "E"
    assert dashboard["committedAfterStash"]["sent"]["etag"] == '"E"'

    # A filter change is fresh, and the old range's validator does not survive it.
    assert dashboard["filter"]["change"] == {"allowStale": False, "etag": None, "isUserInitiated": True}
    assert dashboard["filter"]["range"] == "7d"
    assert dashboard["filter"]["nextPoll"]["etag"] is None
    assert dashboard["filterEtag"]["sent"]["etag"] == '"G"'
