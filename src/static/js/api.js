/**
 * DashboardApi - Network layer for the AI Usage dashboard.
 * Owns fetch calls, the in-flight AbortController, and the
 * isFetching guard. Has no UI side effects except the pricing
 * badge helper (which takes its badge element explicitly).
 *
 * Depends on: window.DashboardUtils (escapeHtml only via callers, not here).
 */
(function () {
  'use strict';

  // Active in-flight abort controller for user-initiated fetches
  let currentAbortController = null;
  let isFetching = false;
  let lastUsageResponse = null;
  let sessionGroupDeferralSupported = true;
  const secondaryControllers = new Set();

  function abortSecondaryRequests() {
    secondaryControllers.forEach((controller) => controller.abort());
    secondaryControllers.clear();
  }

  function buildUsageParams(
    tool,
    timeRange,
    customRange = {},
    { allowStale = false, view = 'full', includeWindowBounds = true, defer = null } = {},
  ) {
    const query = new URLSearchParams({
      tool,
      time_range: timeRange,
    });
    if (view && view !== 'full') query.set('view', view);
    if (!includeWindowBounds) query.set('include_window_bounds', 'false');
    if (view === 'summary' && !includeWindowBounds) query.set('include_cost_breakdown', 'true');
    if (allowStale) query.set('allow_stale', 'true');
    const deferList = Array.isArray(defer)
      ? defer.filter(Boolean)
      : (typeof defer === 'string' && defer.trim() ? [defer.trim()] : []);
    if (deferList.length > 0) query.set('defer', deferList.join(','));
    if (timeRange === 'custom') {
      if (customRange && customRange.start) query.set('start', customRange.start);
      if (customRange && customRange.end) query.set('end', customRange.end);
    }
    return query;
  }

  function rejectsSessionGroupDeferral(errorText) {
    try {
      const detail = JSON.parse(errorText)?.detail;
      return typeof detail === 'string' && detail.startsWith("Unsupported defer value: 'session_groups'.");
    } catch {
      return false;
    }
  }

  async function fetchUsageRepresentation(query, signal, etag) {
    const defer = (query.get('defer') || '').split(',');
    const legacyDefer = defer.filter((token) => token.trim().toLowerCase() !== 'session_groups');
    let mayDowngrade = legacyDefer.length !== defer.length;

    for (;;) {
      if (mayDowngrade && !sessionGroupDeferralSupported) {
        if (legacyDefer.length > 0) query.set('defer', legacyDefer.join(','));
        else query.delete('defer');
        // The validator and stale allowance belong to the original representation.
        query.delete('allow_stale');
        etag = null;
        mayDowngrade = false;
      }

      const options = { signal, cache: 'no-store' };
      if (etag) options.headers = { 'If-None-Match': etag };
      const response = await fetch(`/api/usage?${query.toString()}`, options);
      if (response.ok || response.status === 304) return response;
      const errorText = await response.text();
      if (!mayDowngrade || response.status !== 400 || !rejectsSessionGroupDeferral(errorText)) {
        throw new Error(`API error ${response.status}: ${errorText}`);
      }

      // A page may still be open when the running dashboard switches versions.
      sessionGroupDeferralSupported = false;
      signal.throwIfAborted();
    }
  }

  /**
   * Fetch reference pricing table from /api/pricing.
   * @returns {Promise<object>} pricing payload
   */
  async function fetchPricing() {
    const res = await fetch(`/api/pricing?_ts=${Date.now()}`, { cache: 'no-store' });
    if (!res.ok) {
      throw new Error(`Failed to fetch pricing: ${res.status} ${res.statusText}`);
    }
    return res.json();
  }

  function formatPricingAge(fetchedAt) {
    if (!fetchedAt) return '';
    const fetched = new Date(fetchedAt).getTime();
    if (!Number.isFinite(fetched)) return '';
    const diffMs = Date.now() - fetched;
    if (diffMs < 0) return 'just now';
    const minutes = Math.floor(diffMs / 60000);
    if (minutes < 1) return 'just now';
    if (minutes < 60) return `${minutes}m ago`;
    const hours = Math.floor(minutes / 60);
    if (hours < 48) return `${hours}h ago`;
    return `${Math.floor(hours / 24)}d ago`;
  }

  function updatePricingStatus(badge, metadata) {
    if (!badge) return;
    const escapeHtml = (window.DashboardUtils && window.DashboardUtils.escapeHtml) || ((s) => String(s));
    const meta = metadata && typeof metadata === 'object' ? metadata : {};
    const source = String(meta.source || 'unavailable');
    const age = formatPricingAge(meta.fetched_at);
    const modelCount = meta.models && typeof meta.models === 'object' ? Object.keys(meta.models).length : 0;
    const detail = [
      `source: ${source}`,
      meta.fetched_at ? `fetched: ${meta.fetched_at}` : null,
      meta.stale ? 'stale: true' : 'stale: false',
      meta.error ? `error: ${meta.error}` : null,
      meta.source_url ? `url: ${meta.source_url}` : null,
      modelCount > 0 ? `models: ${modelCount} via LiteLLM` : null,
    ].filter(Boolean).join('; ');
    if ((source === 'litellm' || source === 'litellm-cache') && !meta.stale) {
      const text = age && age !== 'just now' ? `Pricing: live ${age}` : 'Pricing: live just now';
      badge.innerHTML = `<span class="status-dot" aria-hidden="true"></span>${escapeHtml(text)}`;
      badge.title = detail || 'LiteLLM community rates are fresh';
    } else if (meta.stale) {
      badge.innerHTML = `<span class="status-dot status-stale" aria-hidden="true"></span>Pricing: stale`;
      badge.title = detail || 'Using cached/stale rates';
    } else {
      badge.innerHTML = `<span class="status-dot status-offline" aria-hidden="true"></span>Pricing: offline`;
      badge.title = detail || 'Using bundled fallback rates';
    }
  }

  /**
   * Resolve pricing rates for a given model against a pricing payload.
   */
  function getModelRates(pricingData, modelName) {
    if (!pricingData) {
      return null;
    }
    if (pricingData[modelName]) {
      return pricingData[modelName];
    }
    const norm = (modelName || '').toLowerCase().trim();
    const comparable = (value) => String(value || '').toLowerCase().trim().replace(/[\s_.]+/g, '-');
    const sortedPricing = Object.entries(pricingData)
      .filter(([k]) => !String(k).startsWith('__'))
      .sort((a, b) => b[0].length - a[0].length);
    for (const [k, v] of sortedPricing) {
      if (comparable(k) === comparable(norm)) return v;
    }
    for (const [k, v] of sortedPricing) {
      if (comparable(norm).includes(comparable(k))) return v;
    }
    return null;
  }

  /**
   * Abort-aware usage fetch with the same concurrency semantics as the
   * original monolith: user-initiated requests abort the in-flight one,
   * background polls are skipped while a fetch is running.
   *
   * @param {string} tool
   * @param {string} timeRange
   * @param {boolean} [isUserInitiated=false]
   * @param {{start?: string, end?: string}} [customRange]
   * @param {{allowStale?: boolean, etag?: string|null, view?: string, includeWindowBounds?: boolean}} [options]
   *   allowStale lets the server answer with its last validated snapshot while it
   *   rebuilds; etag is sent as If-None-Match so an unchanged snapshot is a 304.
   *   Set includeWindowBounds to false for views that do not display window timestamps.
   * @returns {Promise<{status: 'ok'|'not-modified'|'skipped'|'aborted', data?: object, etag?: string|null}>}
   */
  async function requestUsage(
    tool,
    timeRange,
    isUserInitiated = false,
    customRange = {},
    { allowStale = false, etag = null, view = 'full', includeWindowBounds = true, defer = null } = {},
  ) {
    if (isUserInitiated) {
      if (currentAbortController) {
        currentAbortController.abort();
        currentAbortController = null;
      }
      abortSecondaryRequests();
      isFetching = false;
    } else if (isFetching) {
      return { status: 'skipped' };
    }

    isFetching = true;
    const controller = new AbortController();
    currentAbortController = controller;

    try {
      const query = buildUsageParams(tool, timeRange, customRange, {
        allowStale, view, includeWindowBounds, defer,
      });
      const res = await fetchUsageRepresentation(query, controller.signal, etag);
      if (res.status === 304) {
        return { status: 'not-modified' };
      }
      // Servers without ETag support always answer 200. Keep one body for an
      // exact comparison so a repeated response can reuse the parsed data.
      const body = await res.text();
      if (body !== lastUsageResponse?.body) {
        lastUsageResponse = { body, data: JSON.parse(body) };
      }
      const responseEtag = res.headers && typeof res.headers.get === 'function'
        ? res.headers.get('ETag')
        : null;
      return { status: 'ok', data: lastUsageResponse.data, etag: responseEtag || null };
    } catch (err) {
      if (err && err.name === 'AbortError') {
        return { status: 'aborted' };
      }
      throw err;
    } finally {
      if (currentAbortController === controller) {
        currentAbortController = null;
        isFetching = false;
      }
    }
  }

  function requestMonthBill() {
    return requestUsage('all', 'month', false, {}, {
      view: 'bill',
      includeWindowBounds: false,
    });
  }

  /**
   * Fetch follow-up usage details, heatmap data, or Insights
   * without blocking or disturbing primary usage polling state.
   */
  async function requestUsageStage(
    tool,
    timeRange,
    customRange = {},
    { etag = null, view = 'full', includeWindowBounds = true, defer = null, signal = null } = {},
  ) {
    const controller = new AbortController();
    secondaryControllers.add(controller);
    const onExternalAbort = () => controller.abort();
    if (signal) {
      if (signal.aborted) controller.abort();
      else signal.addEventListener('abort', onExternalAbort, { once: true });
    }
    try {
      const query = buildUsageParams(tool, timeRange, customRange, {
        allowStale: false, view, includeWindowBounds, defer,
      });
      const res = await fetchUsageRepresentation(query, controller.signal, etag);
      if (res.status === 304) {
        return { status: 'not-modified' };
      }
      const body = await res.text();
      const responseEtag = res.headers && typeof res.headers.get === 'function'
        ? res.headers.get('ETag')
        : null;
      return { status: 'ok', data: JSON.parse(body), etag: responseEtag || null };
    } catch (err) {
      if (err && err.name === 'AbortError') {
        return { status: 'aborted' };
      }
      throw err;
    } finally {
      if (signal) signal.removeEventListener('abort', onExternalAbort);
      secondaryControllers.delete(controller);
    }
  }

  /**
   * Fetch one page of grouped sessions from /api/usage/sessions. The server
   * filters by the dashboard query and searches (`q`) across matching groups.
   *
   * @param {{tool?: string, timeRange?: string, start?: string, end?: string,
   *   q?: string, offset?: number, limit?: number}} params
   * @param {{signal?: AbortSignal}} [options]
   * @returns {Promise<{sessions: Array, total: number, offset: number, limit: number, timezone?: string}>}
   *   Rejects on HTTP errors and on abort (AbortError passes through).
   */
  async function requestSessions(
    { tool = 'all', timeRange = '30d', start = '', end = '', q = '', offset = 0, limit = 100 } = {},
    { signal } = {},
  ) {
    const query = new URLSearchParams({
      tool,
      time_range: timeRange,
      offset: String(offset),
      limit: String(limit),
      grouped: 'true',
      include_children: 'true',
    });
    if (timeRange === 'custom') {
      if (start) query.set('start', start);
      if (end) query.set('end', end);
    }
    const text = String(q || '').trim();
    if (text) query.set('q', text);
    const init = { cache: 'no-store' };
    if (signal) init.signal = signal;
    const res = await fetch(`/api/usage/sessions?${query.toString()}`, init);
    if (!res.ok) {
      const errorText = await res.text();
      throw new Error(`API error ${res.status}: ${errorText}`);
    }
    const page = await res.json();
    return {
      ...page,
      sessions: Array.isArray(page && page.sessions) ? page.sessions : [],
      total: Number(page && page.total) || 0,
      offset: Number(page && page.offset) || 0,
      limit: Number(page && page.limit) || limit,
    };
  }

  window.DashboardApi = {
    fetchPricing,
    updatePricingStatus,
    getModelRates,
    requestUsage,
    requestMonthBill,
    requestUsageStage,
    supportsSessionGroupDeferral: () => sessionGroupDeferralSupported,
    abortSecondaryRequests,
    requestSessions,
  };
})();
