"""Sessions tab: the dashboard fetches paged, server-searched sessions only while the tab is open."""

from __future__ import annotations

import functools
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

NODE_SESSIONS_HARNESS = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const dashboardSource = fs.readFileSync(process.argv[1], 'utf8');

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((done, fail) => { resolve = done; reject = fail; });
  return { promise, resolve, reject };
}

async function flush() {
  for (let i = 0; i < 8; i += 1) await Promise.resolve();
  await new Promise((resolve) => setImmediate(resolve));
}

const SEARCH_DELAY = 200;

async function run(scenario) {
  const listeners = {};
  const makeElement = (id, extra = {}) => ({
    id,
    checked: true,
    value: '',
    options: [],
    hidden: false,
    disabled: false,
    textContent: '',
    innerHTML: '',
    attributes: {},
    addEventListener(name, callback) { listeners[`${id}:${name}`] = callback; },
    querySelector() { return null; },
    setAttribute(name, value) { this.attributes[name] = String(value); },
    removeAttribute(name) { delete this.attributes[name]; },
    ...extra,
  });
  const elementsById = {};
  for (const id of [
    'refresh-btn', 'auto-refresh-toggle', 'time-range-select', 'sessions-search', 'sessions-table-body',
    'sessions-count-badge', 'sessions-note', 'sessions-pager', 'sessions-range', 'sessions-prev', 'sessions-next',
  ]) {
    elementsById[id] = makeElement(id);
  }
  for (const id of ['panel-models', 'panel-sessions', 'panel-insights']) {
    elementsById[id] = makeElement(id, { hidden: true });
  }
  const tabs = ['models', 'sessions', 'insights'].map((name) => {
    const attrs = { 'aria-controls': `panel-${name}`, 'aria-selected': name === 'models' ? 'true' : 'false' };
    return {
      name,
      tabIndex: -1,
      getAttribute: (key) => attrs[key],
      setAttribute: (key, value) => { attrs[key] = String(value); },
      addEventListener(event, callback) { listeners[`tab-${name}:${event}`] = callback; },
      focus() {},
    };
  });

  let active = true;
  let activityCallback = null;
  const timers = new Map();
  let nextTimer = 1;
  const sandbox = {
    console, Promise, URLSearchParams, Intl, setInterval, clearInterval, AbortController, Date,
    setTimeout(callback, delay) {
      const id = nextTimer; nextTimer += 1;
      timers.set(id, { callback, delay });
      return id;
    },
    clearTimeout(id) { timers.delete(id); },
  };

  const usageCalls = [];
  const usageScript = [];
  const sessionCalls = [];
  const sessionPages = [];
  const renderedPages = [];

  const document = {
    readyState: 'loading',
    documentElement: { getAttribute() { return null; }, setAttribute() {} },
    addEventListener(name, callback) { if (name === 'DOMContentLoaded') sandbox.ready = callback; },
    getElementById: (id) => elementsById[id] || null,
    querySelectorAll: (selector) => (selector === '.details-tab' ? tabs : []),
    dispatchEvent() {},
  };
  const window = {
    PageActivity: {
      isActive: () => active,
      onChange(callback) { activityCallback = callback; return () => {}; },
    },
    DashboardApi: {
      requestUsage: async (tool, timeRange, isUserInitiated, custom, options) => {
        usageCalls.push({ tool, timeRange, isUserInitiated, options: { ...options } });
        const next = usageScript.shift();
        if (next instanceof Error) throw next;
        return next;
      },
      requestSessions: (params, { signal } = {}) => {
        const entry = { params: { ...params }, signal, pending: deferred() };
        sessionCalls.push(entry);
        return entry.pending.promise;
      },
      fetchPricing: async () => ({}),
      updatePricingStatus() {},
    },
    DashboardUtils: {
      formatUsd: String, formatRate: String, formatCompactSig: String,
      formatInt: (value) => Number(value).toLocaleString('en-US'),
      formatDateTime: () => 'date 12:34',
      showToast() {},
    },
    DashboardAnalytics: { updateAnalytics() {} },
    DashboardTables: {
      renderModelLedger() {}, renderModelTable() {},
      renderSessionsTable(page, ctx) {
        renderedPages.push({ marker: page.marker, searchQuery: ctx.searchQuery });
        ctx.tbody.innerHTML = `rows:${page.marker}`;
        ctx.countBadge.textContent = `${page.total} sessions`;
      },
    },
    DashboardCharts: { updateCharts() {} },
  };
  Object.assign(sandbox, { window, document });
  vm.runInNewContext(dashboardSource, sandbox, { filename: 'dashboard.js' });

  const summaryPayload = (marker, sessionCount = 250) => ({
    summary: { session_count: sessionCount }, analytics: {}, models: [], timezone: 'UTC', marker, pricing: { __meta__: {} },
  });
  const ok = (marker, etag, sessionCount) => ({ status: 'ok', data: summaryPayload(marker, sessionCount), etag });
  const makePage = (marker, offset, count = 100, total = 250) => ({
    marker, offset, total, limit: 100, timezone: 'UTC',
    sessions: Array.from({ length: count }, (_, i) => ({ id: `${marker}-${i}` })),
  });
  const firePoll = async () => {
    const pollTimers = Array.from(timers.entries()).filter(([, timer]) => timer.delay !== SEARCH_DELAY);
    const [id, timer] = pollTimers.pop();
    timers.delete(id);
    timer.callback();
    await flush();
  };
  const fireSearchTimer = async () => {
    const searchTimers = Array.from(timers.entries()).filter(([, timer]) => timer.delay === SEARCH_DELAY);
    const [id, timer] = searchTimers.pop();
    timers.delete(id);
    timer.callback();
    await flush();
  };
  const searchTimerCount = () => Array.from(timers.values()).filter((t) => t.delay === SEARCH_DELAY).length;
  const typeSearch = (value) => {
    elementsById['sessions-search'].value = value;
    listeners['sessions-search:input']({ target: { value } });
  };
  const respond = async (index, page) => { sessionCalls[index].pending.resolve(page); await flush(); };
  const steps = {};

  if (scenario === 'search-debounce') {
    usageScript.push(ok('A', '"A"'));
    sandbox.ready();
    await flush();
    listeners['tab-sessions:click']();
    typeSearch('new');
    // A response can arrive after typing and before the debounce timer fires.
    await respond(0, makePage('obsolete', 0));
    steps.beforeDelay = renderedPages.map((page) => page.marker);
    await fireSearchTimer();
    await respond(1, makePage('matching', 0));
    steps.final = renderedPages.at(-1);
    typeSearch('other');
    steps.pending = elementsById['sessions-table-body'].innerHTML;
    steps.pagerHidden = elementsById['sessions-pager'].hidden;
    return steps;
  }

  if (scenario === 'init-failure') {
    // The first usage request fails, so no dashboard query is applied yet.
    usageScript.push(new Error('server down'));
    sandbox.ready();
    await flush();
    listeners['tab-sessions:click']();
    await flush();
    steps.opened = {
      calls: sessionCalls.length,
      html: elementsById['sessions-table-body'].innerHTML,
    };
    // As soon as usage loads, the open tab fetches its page.
    usageScript.push(ok('A', '"A"'));
    listeners['refresh-btn:click']();
    await flush();
    steps.recovered = { calls: sessionCalls.length, params: sessionCalls[0] && sessionCalls[0].params };
    await respond(0, makePage('P0', 0));
    steps.rendered = elementsById['sessions-table-body'].innerHTML;
    return steps;
  }

  if (scenario === 'next-superseded') {
    usageScript.push(ok('A', '"A"'));
    sandbox.ready();
    await flush();
    listeners['tab-sessions:click']();
    await flush();
    await respond(0, makePage('P0', 0, 100, 1234));
    // Next is in flight at offset 100 when a poll's background refresh supersedes it and fails.
    listeners['sessions-next:click']();
    await flush();
    usageScript.push(ok('U0', '"U0"'));
    await firePoll();
    steps.refreshOffset = sessionCalls[sessionCalls.length - 1].params.offset;
    steps.nextAborted = sessionCalls[1].signal.aborted;
    sessionCalls[sessionCalls.length - 1].pending.reject(new Error('refresh failed'));
    await flush();
    steps.failed = {
      html: elementsById['sessions-table-body'].innerHTML,
      noteHidden: elementsById['sessions-note'].hidden,
      range: elementsById['sessions-range'].textContent,
      pagerHidden: elementsById['sessions-pager'].hidden,
      prevDisabled: elementsById['sessions-prev'].disabled,
      nextDisabled: elementsById['sessions-next'].disabled,
    };
    // The next refresh asks for the shown page again, and success clears the note.
    usageScript.push(ok('U1', '"U1"'));
    await firePoll();
    steps.retryOffset = sessionCalls[sessionCalls.length - 1].params.offset;
    await respond(sessionCalls.length - 1, makePage('P0b', 0, 100, 1234));
    steps.recovered = {
      html: elementsById['sessions-table-body'].innerHTML,
      noteHidden: elementsById['sessions-note'].hidden,
      range: elementsById['sessions-range'].textContent,
    };
    return steps;
  }

  // init renders the summary view; the Sessions tab is closed.
  usageScript.push(ok('A', '"A"'));
  sandbox.ready();
  await flush();
  steps.usageView = usageCalls[0].options.view;
  steps.badgeBeforeOpen = elementsById['sessions-count-badge'].textContent;

  // Closed tab: polls (304 and 200) never request sessions.
  usageScript.push({ status: 'not-modified' });
  await firePoll();
  usageScript.push(ok('B', '"B"'));
  await firePoll();
  steps.closedCalls = sessionCalls.length;
  steps.pollViews = usageCalls.map((call) => call.options.view);

  // Opening the tab fetches the first page with the applied query.
  listeners['tab-sessions:click']();
  await flush();
  steps.open = {
    calls: sessionCalls.length,
    params: sessionCalls[0].params,
    panelHidden: elementsById['panel-sessions'].hidden,
    busy: elementsById['sessions-table-body'].attributes['aria-busy'] || null,
    loadingRow: elementsById['sessions-table-body'].innerHTML.includes('Loading sessions'),
  };
  await respond(0, makePage('P0', 0));
  steps.firstPage = {
    rendered: renderedPages.slice(),
    range: elementsById['sessions-range'].textContent,
    pagerHidden: elementsById['sessions-pager'].hidden,
    prevDisabled: elementsById['sessions-prev'].disabled,
    nextDisabled: elementsById['sessions-next'].disabled,
    busy: elementsById['sessions-table-body'].attributes['aria-busy'] || null,
  };

  // Next page. A 304 poll leaves the open tab alone; a 200 poll keeps the offset and refetches it.
  listeners['sessions-next:click']();
  await flush();
  steps.nextCall = sessionCalls[1].params;
  steps.nextLocked = elementsById['sessions-next'].disabled;
  await respond(1, makePage('P1', 100));
  steps.secondPage = elementsById['sessions-range'].textContent;
  usageScript.push({ status: 'not-modified' });
  await firePoll();
  steps.notModifiedCalls = sessionCalls.length;
  usageScript.push(ok('U2', '"U2"'));
  await firePoll();
  steps.pollRefresh = { calls: sessionCalls.length, params: sessionCalls[2].params };
  await respond(2, makePage('P1b', 100));

  // Changing the dashboard filters resets to the first page of the new applied query.
  usageScript.push(ok('F', '"F"'));
  elementsById['time-range-select'].value = '7d';
  listeners['time-range-select:change']({ target: { value: '7d' } });
  await flush();
  steps.filter = { calls: sessionCalls.length, params: sessionCalls[3].params };
  await respond(3, makePage('F0', 0));

  // The page empties beneath the reader (total shrank to 90): step back to the last page.
  usageScript.push(ok('U3', '"U3"'));
  await firePoll();
  listeners['sessions-next:click']();
  await flush();
  await respond(5, makePage('empty', 100, 0, 90));
  steps.stepBack = { calls: sessionCalls.length, params: sessionCalls[6].params };
  await respond(6, makePage('P0c', 0, 90, 90));
  steps.stepBackRange = elementsById['sessions-range'].textContent;

  // Search: debounced, resets to the first page, sends q.
  typeSearch('  claude ');
  steps.searchBeforeDelay = sessionCalls.length;
  await fireSearchTimer();
  steps.search = { calls: sessionCalls.length, params: sessionCalls[7].params };
  await respond(7, makePage('S', 0, 3, 3));
  steps.searchRendered = renderedPages[renderedPages.length - 1];

  // A superseded search response is never committed.
  typeSearch('a');
  await fireSearchTimer();
  typeSearch('ab');
  await fireSearchTimer();
  const staleIndex = sessionCalls.length - 2;
  const freshIndex = sessionCalls.length - 1;
  steps.superseded = {
    staleAborted: sessionCalls[staleIndex].signal.aborted,
    freshQuery: sessionCalls[freshIndex].params.q,
  };
  const renderedBefore = renderedPages.length;
  await respond(freshIndex, makePage('fresh', 0, 2, 2));
  await respond(staleIndex, makePage('stale', 0, 9, 9));
  steps.superseded.rendered = renderedPages.slice(renderedBefore).map((page) => page.marker);

  // Two refreshes of the same page: only the newest answer is committed, even if it lands first.
  usageScript.push(ok('U4', '"U4"'));
  await firePoll();
  usageScript.push(ok('U5', '"U5"'));
  await firePoll();
  const olderIndex = sessionCalls.length - 2;
  const newerIndex = sessionCalls.length - 1;
  const renderedBeforeRefresh = renderedPages.length;
  await respond(newerIndex, makePage('newer', 0, 2, 2));
  await respond(olderIndex, makePage('older', 0, 2, 2));
  steps.superseded.sameKeyRendered = renderedPages.slice(renderedBeforeRefresh).map((page) => page.marker);

  // Closing the tab cancels the pending debounce and the in-flight request.
  typeSearch('zzz');
  const inflightBefore = sessionCalls.length;
  listeners['tab-insights:click']();
  await flush();
  steps.closed = {
    searchTimers: searchTimerCount(),
    noNewCalls: sessionCalls.length === inflightBefore,
  };
  usageScript.push(ok('C', '"C"'));
  await firePoll();
  usageScript.push({ status: 'not-modified' });
  await firePoll();
  steps.afterClose = sessionCalls.length === inflightBefore;

  // Reopening uses the typed search; hiding the page aborts, returning refetches once.
  listeners['tab-sessions:click']();
  await flush();
  const reopen = sessionCalls[sessionCalls.length - 1];
  steps.reopenQuery = reopen.params.q;
  const beforeHide = sessionCalls.length;
  active = false;
  activityCallback(false);
  await flush();
  steps.hiddenAborted = reopen.signal.aborted;
  steps.hiddenNoFetch = sessionCalls.length === beforeHide;
  active = true;
  activityCallback(true);
  await flush();
  steps.reactivated = sessionCalls.length - beforeHide;

  // A failed request shows an inline error and does not toast.
  const failing = sessionCalls[sessionCalls.length - 1];
  failing.pending.reject(new Error('boom'));
  await flush();
  steps.error = elementsById['sessions-table-body'].innerHTML;
  steps.errorPagerHidden = elementsById['sessions-pager'].hidden;

  // Recover with a valid page, then fail a background refresh: the rows stay, a note appears.
  usageScript.push(ok('U6', '"U6"'));
  await firePoll();
  await respond(sessionCalls.length - 1, makePage('R', 0, 100, 120));
  steps.recovered = {
    html: elementsById['sessions-table-body'].innerHTML,
    noteHidden: elementsById['sessions-note'].hidden,
  };
  usageScript.push(ok('U7', '"U7"'));
  await firePoll();
  sessionCalls[sessionCalls.length - 1].pending.reject(new Error('refresh failed'));
  await flush();
  steps.refreshFailed = {
    html: elementsById['sessions-table-body'].innerHTML,
    noteHidden: elementsById['sessions-note'].hidden,
    note: elementsById['sessions-note'].textContent,
    pagerHidden: elementsById['sessions-pager'].hidden,
  };

  // A failed Next keeps the current page, its range and its offset.
  listeners['sessions-next:click']();
  await flush();
  steps.nextAttempt = sessionCalls[sessionCalls.length - 1].params.offset;
  sessionCalls[sessionCalls.length - 1].pending.reject(new Error('next failed'));
  await flush();
  steps.nextFailed = {
    html: elementsById['sessions-table-body'].innerHTML,
    noteHidden: elementsById['sessions-note'].hidden,
    range: elementsById['sessions-range'].textContent,
    nextDisabled: elementsById['sessions-next'].disabled,
  };

  // The next successful refresh (same offset as the shown page) clears the note.
  usageScript.push(ok('U8', '"U8"'));
  await firePoll();
  steps.retryOffset = sessionCalls[sessionCalls.length - 1].params.offset;
  await respond(sessionCalls.length - 1, makePage('R2', 0, 100, 120));
  steps.noteCleared = {
    html: elementsById['sessions-table-body'].innerHTML,
    noteHidden: elementsById['sessions-note'].hidden,
  };

  // A dashboard query change while the tab is closed resets the badge to the new summary.
  listeners['tab-insights:click']();
  await flush();
  steps.badgeBeforeChange = elementsById['sessions-count-badge'].textContent;
  usageScript.push(ok('G', '"G"', 77));
  elementsById['time-range-select'].value = 'all';
  listeners['time-range-select:change']({ target: { value: 'all' } });
  await flush();
  steps.badgeAfterChange = elementsById['sessions-count-badge'].textContent;
  return steps;
}

run(process.argv[2]).then((steps) => process.stdout.write(JSON.stringify(steps)));
"""


@functools.lru_cache(maxsize=1)
def _run_harness(scenario: str = "main") -> dict[str, object]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the dashboard integration harness")

    js_dir = Path(__file__).resolve().parents[1] / "src" / "static" / "js"
    result = subprocess.run(
        [node, "-e", NODE_SESSIONS_HARNESS, str(js_dir / "dashboard.js"), scenario],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
    )
    return json.loads(result.stdout)


def test_dashboard_requests_summary_and_never_fetches_sessions_while_tab_closed() -> None:
    steps = _run_harness()

    assert steps["usageView"] == "summary"
    assert steps["pollViews"] == ["summary", "summary", "summary"]
    assert steps["closedCalls"] == 0
    # Before the tab loads a page, the badge reads the summary's session count.
    assert steps["badgeBeforeOpen"] == "250 sessions"


def test_opening_the_tab_fetches_the_first_page_with_the_applied_query() -> None:
    steps = _run_harness()

    assert steps["open"]["calls"] == 1
    assert steps["open"]["params"] == {
        "tool": "all",
        "timeRange": "month",
        "start": "",
        "end": "",
        "q": "",
        "offset": 0,
        "limit": 100,
    }
    assert steps["open"]["panelHidden"] is False
    assert steps["open"]["busy"] == "true"
    assert steps["open"]["loadingRow"] is True
    assert steps["firstPage"]["rendered"] == [{"marker": "P0", "searchQuery": ""}]
    assert steps["firstPage"]["range"] == "1–100 of 250"
    assert steps["firstPage"]["pagerHidden"] is False
    assert steps["firstPage"]["prevDisabled"] is True
    assert steps["firstPage"]["nextDisabled"] is False
    assert steps["firstPage"]["busy"] is None


def test_paging_and_polls_preserve_the_offset_and_step_back_on_empty_pages() -> None:
    steps = _run_harness()

    assert steps["nextCall"]["offset"] == 100
    assert steps["nextLocked"] is True
    assert steps["secondPage"] == "101–200 of 250"
    # A 304 poll (store unchanged) never refetches the open tab.
    assert steps["notModifiedCalls"] == 2
    # A poll that renders (200) refetches the open tab at the same offset.
    assert steps["pollRefresh"]["calls"] == 3
    assert steps["pollRefresh"]["params"]["offset"] == 100
    # Filters reset to the first page and use the newly applied range.
    assert steps["filter"]["params"]["timeRange"] == "7d"
    assert steps["filter"]["params"]["offset"] == 0
    # The page emptied (total shrank to 90): step back to the last available page.
    assert steps["stepBack"]["params"]["offset"] == 0
    assert steps["stepBackRange"] == "1–90 of 90"


def test_search_is_debounced_server_side_and_resets_to_the_first_page() -> None:
    steps = _run_harness()

    assert steps["searchBeforeDelay"] == 7
    assert steps["search"]["calls"] == 8
    assert steps["search"]["params"]["q"] == "claude"
    assert steps["search"]["params"]["offset"] == 0
    assert steps["searchRendered"] == {"marker": "S", "searchQuery": "claude"}


def test_search_invalidates_older_results_before_debounce() -> None:
    steps = _run_harness("search-debounce")
    assert steps["beforeDelay"] == []
    assert steps["final"] == {"marker": "matching", "searchQuery": "new"}


def test_search_clears_rows_and_pager_from_previous_query() -> None:
    steps = _run_harness("search-debounce")
    assert "Loading sessions" in steps["pending"]
    assert steps["pagerHidden"] is True


def test_superseded_search_response_is_not_committed() -> None:
    steps = _run_harness()

    assert steps["superseded"]["staleAborted"] is True
    assert steps["superseded"]["freshQuery"] == "ab"
    assert steps["superseded"]["rendered"] == ["fresh"]
    assert steps["superseded"]["sameKeyRendered"] == ["newer"]


def test_closing_the_tab_or_hiding_the_page_stops_sessions_work() -> None:
    steps = _run_harness()

    assert steps["closed"] == {"searchTimers": 0, "noNewCalls": True}
    assert steps["afterClose"] is True
    # The search typed while the tab was open is used when it reopens.
    assert steps["reopenQuery"] == "zzz"
    assert steps["hiddenAborted"] is True
    assert steps["hiddenNoFetch"] is True
    assert steps["reactivated"] == 1


def test_failed_refresh_keeps_the_valid_page_and_shows_an_inline_note() -> None:
    steps = _run_harness()

    assert steps["recovered"] == {"html": "rows:R", "noteHidden": True}
    # A failed background refresh keeps the rows and shows a note; it never swaps in the error row.
    assert steps["refreshFailed"]["html"] == "rows:R"
    assert steps["refreshFailed"]["noteHidden"] is False
    assert "Couldn't refresh sessions" in steps["refreshFailed"]["note"]
    assert steps["refreshFailed"]["pagerHidden"] is False
    # A failed Next keeps the current page and offset.
    assert steps["nextAttempt"] == 100
    assert steps["nextFailed"] == {
        "html": "rows:R",
        "noteHidden": False,
        "range": "1–100 of 120",
        "nextDisabled": False,
    }
    assert steps["retryOffset"] == 0
    assert steps["noteCleared"] == {"html": "rows:R2", "noteHidden": True}


def test_failed_refresh_that_supersedes_next_keeps_the_shown_page() -> None:
    steps = _run_harness("next-superseded")

    assert steps["refreshOffset"] == 100
    assert steps["nextAborted"] is True
    assert steps["failed"] == {
        "html": "rows:P0",
        "noteHidden": False,
        "range": "1–100 of 1,234",
        "pagerHidden": False,
        "prevDisabled": True,
        "nextDisabled": False,
    }
    assert steps["retryOffset"] == 0
    assert steps["recovered"] == {"html": "rows:P0b", "noteHidden": True, "range": "1–100 of 1,234"}


def test_opening_the_tab_before_usage_loads_shows_a_state_then_fetches_when_ready() -> None:
    steps = _run_harness("init-failure")

    assert steps["opened"]["calls"] == 0
    assert "Loading sessions" not in steps["opened"]["html"]
    assert "aren't available until usage data loads" in steps["opened"]["html"]
    assert steps["recovered"]["calls"] == 1
    assert steps["recovered"]["params"]["offset"] == 0
    assert steps["rendered"] == "rows:P0"


def test_query_change_while_tab_is_closed_resets_the_badge_to_the_summary_count() -> None:
    steps = _run_harness()

    assert steps["badgeBeforeChange"] == "120 sessions"
    assert steps["badgeAfterChange"] == "77 sessions"


def test_sessions_load_error_is_shown_inside_the_panel() -> None:
    steps = _run_harness()

    assert "Couldn't load sessions" in steps["error"]
    assert steps["errorPagerHidden"] is True


NODE_API_HARNESS = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const calls = [];
const window = {};
const sandbox = {
  window, URLSearchParams, AbortController, Date,
  fetch: async (url, init) => {
    calls.push({ url, aborted: Boolean(init.signal && init.signal.aborted) });
    return { ok: true, status: 200, json: async () => ({ sessions: [{ id: 'a' }], total: 7, offset: 100, limit: 100 }) };
  },
};
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), sandbox, { filename: 'api.js' });
(async () => {
  const controller = new AbortController();
  const page = await window.DashboardApi.requestSessions(
    { tool: 'codex', timeRange: 'custom', start: '2026-01-01', end: '2026-02-01', q: ' Foo ', offset: 100, limit: 100 },
    { signal: controller.signal },
  );
  await window.DashboardApi.requestSessions({ tool: 'all', timeRange: '30d', start: 'ignored' });
  process.stdout.write(JSON.stringify({ calls, page }));
})();
"""


def test_request_sessions_builds_the_paged_query() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the dashboard integration harness")

    api_js = Path(__file__).resolve().parents[1] / "src" / "static" / "js" / "api.js"
    result = subprocess.run(
        [node, "-e", NODE_API_HARNESS, str(api_js)],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
    )
    observed = json.loads(result.stdout)

    assert [call["url"] for call in observed["calls"]] == [
        "/api/usage/sessions?tool=codex&time_range=custom&offset=100&limit=100&grouped=true&include_children=true"
        "&start=2026-01-01&end=2026-02-01&q=Foo",
        "/api/usage/sessions?tool=all&time_range=30d&offset=0&limit=100&grouped=true&include_children=true",
    ]
    assert observed["page"]["sessions"] == [{"id": "a"}]
    assert observed["page"]["total"] == 7


NODE_TABLES_HARNESS = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const window = {};
const sandbox = { window, console, Intl };
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), sandbox, { filename: 'utils.js' });
vm.runInNewContext(fs.readFileSync(process.argv[2], 'utf8'), sandbox, { filename: 'tables.js' });
const { page, searchQuery } = JSON.parse(fs.readFileSync(0, 'utf8'));
const badge = { textContent: '' };
const tbody = { innerHTML: '', onclick: null, querySelector: () => null };
window.DashboardTables.renderSessionsTable(page, { tbody, countBadge: badge, searchQuery });
const initial = tbody.innerHTML;
let expanded = '', collapsed = '';
if (tbody.onclick && initial.includes('data-session-toggle="0"')) {
  const button = { dataset: { sessionToggle: '0' } };
  tbody.onclick({ target: { closest: () => button } });
  expanded = tbody.innerHTML;
  tbody.onclick({ target: { closest: () => button } });
  collapsed = tbody.innerHTML;
}
process.stdout.write(JSON.stringify({ badge: badge.textContent, rows: initial, expanded, collapsed }));
"""

def test_expansion_persists_across_reordered_refresh() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the dashboard integration harness")
    js_dir = Path(__file__).resolve().parents[1] / "src" / "static" / "js"
    script = r"""
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert');
const window = {}, sandbox = { window, console, Intl };
for (const path of process.argv.slice(1)) vm.runInNewContext(fs.readFileSync(path, 'utf8'), sandbox);
const table = () => ({ innerHTML: '', querySelector: () => null });
const body = table(), other = table();
const group = (tool, id, label) => ({tool, id, title: label,
  children: Array.from({length: 4}, (_, i) => ({title: label + i}))});
const a = () => group('codex', 'same', 'A'), b = () => group('claude-code', 'same', 'B');
const c = () => group('codex', 'other', 'C');
const render = (tbody, sessions) => window.DashboardTables.renderSessionsTable({sessions}, {tbody});
const click = (tbody, i) => tbody.onclick({target: {closest: () => ({dataset: {sessionToggle: String(i)}})}});
render(body, [a(), b(), c()]);
click(body, 0);
assert.ok(body.innerHTML.includes('A3'));
render(body, [c(), b(), {...a(), children: [...a().children, {title: 'new-child'}]}]);
assert.ok(body.innerHTML.includes('new-child'));
assert.ok(!body.innerHTML.includes('B3') && !body.innerHTML.includes('C3'));
render(other, [a()]);
assert.ok(!other.innerHTML.includes('A3'));
click(body, 2);
render(body, [a(), b(), c()]);
assert.ok(!body.innerHTML.includes('A3'));
"""
    result = subprocess.run([node, "-e", script, str(js_dir / "utils.js"), str(js_dir / "tables.js")],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_model_table_distinguishes_partial_and_mixed_costs() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the dashboard integration harness")
    js_dir = Path(__file__).resolve().parents[1] / "src" / "static" / "js"
    script = r"""
const fs = require('node:fs'), vm = require('node:vm');
const window = { DashboardApi: { getModelRates: () => null } };
const document = { getElementById: () => null };
const sandbox = { window, document, console, Intl };
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), sandbox);
vm.runInNewContext(fs.readFileSync(process.argv[2], 'utf8'), sandbox);
function render(row) {
  const tbody = { innerHTML: '', closest: () => null }, banner = { textContent: '', hidden: true };
  window.DashboardTables.renderModelTable([row], { tbody, unpricedBanner: banner });
  const ledger = { innerHTML: '', setAttribute() {}, removeAttribute() {} };
  window.DashboardTables.renderModelLedger([row], ledger);
  return { html: tbody.innerHTML, banner: banner.textContent, ledger: ledger.innerHTML };
}
const base = { model: 'gpt-6-luna', tool: 'codex', total_tokens: 10, est_cost_cached_usd: 2.5 };
process.stdout.write(JSON.stringify({
  partial: render({ ...base, pricing_status: 'mixed', cost_available: false, unpriced: true }),
  mixed: render({ ...base, pricing_status: 'mixed', cost_available: true }),
  unknown: render({ ...base, pricing_status: 'unpriced', cost_available: false, unpriced: true }),
}));
"""
    result = subprocess.run([node, "-e", script, str(js_dir / "utils.js"), str(js_dir / "tables.js")],
                            check=True, capture_output=True, text=True, timeout=20)
    rows = json.loads(result.stdout)
    assert "$2.5000" in rows["partial"]["html"]
    assert "Some costs are unavailable. The displayed amount is a partial total." in rows["partial"]["html"]
    assert 'aria-label="Partial total $2.50. Some costs are unavailable."' in rows["partial"]["ledger"]
    assert 'aria-label="Cost unavailable"' in rows["unknown"]["ledger"]
    assert "$2.50" not in rows["unknown"]["ledger"]
    assert "no catalog rate" not in rows["unknown"]["html"]
    assert "reported and others are estimated" in rows["mixed"]["html"]


def _render_sessions(page: dict, search_query: str = "") -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the dashboard integration harness")

    js_dir = Path(__file__).resolve().parents[1] / "src" / "static" / "js"
    result = subprocess.run(
        [node, "-e", NODE_TABLES_HARNESS, str(js_dir / "utils.js"), str(js_dir / "tables.js")],
        input=json.dumps({"page": page, "searchQuery": search_query}),
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
    )

    return json.loads(result.stdout)


def test_sessions_count_badge_formats_thousands() -> None:
    rendered = _render_sessions({"sessions": [], "total": 1234}, search_query="x")
    assert rendered["badge"] == "1,234 matching sessions"


def test_individual_children_render_with_expandable_overflow() -> None:
    children = [
        {"id": f"child-{i}<x>", "title": f"Child {i}<x>", "tool": "codex",
         "model": "terra", "total_tokens": i + 1}
        for i in range(5)
    ]
    rendered = _render_sessions({"total": 1, "sessions": [{
        "id": "root", "title": "Root", "tool": "codex", "total_tokens": 99,
        "children": children, "breakdown": [{"title": "Driver"}, {"title": "Codex subagents"}],
    }]})
    rows = re.findall(r"<tr\b[^>]*>.*?</tr>", rendered["rows"], re.DOTALL)
    assert len(rows) == 5
    assert "<strong>99</strong>" in rows[0]
    assert "Child 0&lt;x&gt;" in rows[1] and "child-0&lt;x&gt;" in rows[1]
    assert "Codex" in rows[1] and "terra" in rows[1]
    assert "Child 2" in rows[3] and "Child 3" not in rendered["rows"]
    assert 'aria-expanded="false"' in rows[4] and "2 more" in rows[4]
    assert "Driver" not in rendered["rows"] and "Codex subagents" not in rendered["rows"]
    assert "Child 4" in rendered["expanded"] and 'aria-expanded="true"' in rendered["expanded"]
    assert ">Show less</button>" in rendered["expanded"]
    assert rendered["collapsed"] == rendered["rows"]


@pytest.mark.parametrize("count", [0, 3])
def test_three_or_fewer_children_have_no_overflow(count: int) -> None:
    rendered = _render_sessions({"total": 1, "sessions": [{
        "id": "root", "title": "Root", "children": [
            {"id": str(i), "title": f"Child {i}"} for i in range(count)
        ], "breakdown": [{"title": "Driver"}],
    }]})
    assert len(re.findall(r"<tr\b", rendered["rows"])) == count + 1
    assert "data-session-toggle" not in rendered["rows"]
    assert "Driver" not in rendered["rows"]


def test_one_hidden_child_has_singular_accessible_label() -> None:
    rendered = _render_sessions({"total": 1, "sessions": [{
        "id": "root", "children": [{"id": str(i)} for i in range(4)],
    }]})
    assert 'aria-label="Show 1 more session"' in rendered["rows"]


def test_sessions_table_renders_a_driver_and_subagent_rollup_below_the_main_session() -> None:
    rendered = _render_sessions({
        "total": 2,
        "sessions": [
            {
                "id": "main-id", "title": "Main <session>", "tool": "codex",
                "model": "sol", "total_tokens": 35, "cost_available": True,
                "cost_cached_usd": 0.3, "cost_partial": True,
                "breakdown": [
                    {
                        "title": "Driver", "tool": "codex",
                        "model": "sol", "total_tokens": 20, "cost_cached_usd": 0.3,
                    },
                    {
                        "title": "Claude subagents", "tool": "claude-code",
                        "total_tokens": 15, "cost_available": False,
                    },
                ],
            },
            {"id": "other-id", "title": "Other session", "total_tokens": 10},
        ],
    })

    main, driver, claude, other = re.findall(r"<tr\b[^>]*>.*?</tr>", rendered["rows"], re.DOTALL)
    assert rendered["badge"] == "2 sessions"
    assert "Main &lt;session&gt;" in main and "main-id" in main
    assert "<strong>35</strong>" in main and "$0.3000" in main
    assert ">partial</span>" in main
    assert ">Driver</strong>" in driver and "<strong>20</strong>" in driver
    assert "Claude subagents" in claude and "<strong>15</strong>" in claude
    assert "session-row--detail" in driver and "session-row--last-detail" in claude
    assert "cell-sub" not in driver and "cell-sub" not in claude
    assert 'class="provider"' in main
    assert 'class="provider"' not in driver and 'class="provider"' not in claude
    assert "<td>—</td>" in claude and "unpriced" not in claude and 'class="chip"' not in claude
    assert "Other session" in other and "<strong>10</strong>" in other
