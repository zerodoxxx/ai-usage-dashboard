/**
 * AI Tools Usage & Cost Visualizer - Thin Orchestrator
 * Owns state, the drum register and readout, event wiring, polling timer,
 * theme toggle and UI dispatch. Data fetching lives in api.js, rendering in
 * charts.js / tables.js / analytics.js, shared helpers in utils.js.
 *
 * Load order (see index.html): activity.js, odometer.js, utils.js, api.js, charts.js,
 * tables.js, analytics.js, then this file.
 */
(function () {
  'use strict';

  // activity.js is always loaded first on the page; harnesses that omit it get an always-active stub.
  const PageActivity = window.PageActivity || { isActive: () => true, onChange: () => () => {} };

  const THEME_KEY = 'aiud.theme';
  const DEFAULT_TIME_RANGE = 'month';
  const DEFAULT_REFRESH_INTERVAL_MS = 10 * 60 * 1000;
  const STAGE2_TIMEOUT_MS = 15000;
  const STAGE2_MAX_RETRIES = 2;
  const STAGE2_RETRY_DELAYS_MS = [1000, 2000];

  const RANGE_PHRASES = {
    all: 'all time',
    month: 'this month',
    '30d': 'past 30 days',
    '7d': 'past 7 days',
    '24h': 'past 24 hours',
    today: 'today',
  };

  const PROJECTION_PHRASES = {
    all_run_rate: "Projected from the all-time daily average",
    current_month_run_rate: "Projected from this month's daily average",
    custom_run_rate: "Projected from the selected range's daily average",
    '30d_run_rate': "Projected from the past 30 days' daily average",
    '7d_run_rate': "Projected from the past 7 days' daily average",
    '24h_run_rate': "Projected from the past 24 hours' daily average",
    today_run_rate: "Projected from today's daily average",
  };
  const PROJECTION_DEFAULT = "Projected from this period's daily average";

  const EMPTY_VALUE = '–';
  const NO_USAGE = 'No usage in this period';
  let hasRenderedOnce = false;
  let lastUsageRender = null;
  // ETag and defer representation of the payload currently on screen, keyed by request.
  // Only a payload that finished rendering is committed; sent as If-None-Match by polls.
  let committedUsage = null;
  // The dashboard never downloads the full sessions list; the Sessions tab pages its own.
  const USAGE_VIEW = 'summary';
  const INSIGHTS_DEFER = ['comparison', 'session_groups'];
  const BILL_DEFER = ['heatmap', ...INSIGHTS_DEFER];
  const SESSION_GROUP_FIELDS = ['avg_cost_per_session_usd', 'avg_tokens_per_session', 'top_sessions'];
  const BILL_SUBSET_FIELDS = [
    'summary',
    'models',
    'tool_costs',
    'timeline',
    'timeline_by_model',
    'timeline_by_tool',
    'hourly_timeline',
    'store',
    'pricing',
    'unpriced_models',
  ];
  let insightsOpen = false;
  let stage2Controller = null;
  let cancelLandingDelay = null;
  let loadLandingDetails = null;
  let detailsRequested = false;
  let visualsLoading = null;

  function requestLandingDetails() {
    // A scroll or tab selection may precede the first bill on a cold launch.
    detailsRequested = true;
    loadLandingDetails?.();
  }

  function loadVisualizations() {
    if (visualsLoading) return visualsLoading;
    const placeholders = Array.from(document.querySelectorAll('script[type="application/x-dashboard-lazy"]'));
    if (!placeholders.length) return Promise.resolve();
    visualsLoading = Promise.allSettled(placeholders.map((placeholder) => new Promise((resolve, reject) => {
      const script = document.createElement('script');
      script.src = placeholder.getAttribute('data-src');
      script.onload = () => { placeholder.remove(); resolve(); };
      script.onerror = () => { script.remove(); reject(new Error(`Could not load ${script.src}`)); };
      document.head.appendChild(script);
    }))).then((results) => {
      const failures = results.filter((result) => result.status === 'rejected');
      if (failures.length) {
        visualsLoading = null;
        for (const failure of failures) console.error('Failed to load dashboard visualizations:', failure.reason);
      }
    });
    return visualsLoading;
  }
  let insightsController = null;
  let insightsFetchState = null;
  let committedSnapshotId = 0;
  const deferredErrors = { heatmap: false, insights: false };

  function usageValidatorKey(request) {
    return JSON.stringify([request.tool, request.timeRange, request.start, request.end, USAGE_VIEW]);
  }

  function isStagedRequest(request) {
    return Boolean(request && request.timeRange === 'month');
  }

  function deferredSections(data) {
    return Array.isArray(data && data.deferred) ? data.deferred.filter(Boolean) : [];
  }

  function committedDeferForData(data) {
    const deferred = deferredSections(data);
    const sections = BILL_DEFER.filter((section) => deferred.includes(section));
    return sections.length > 0 ? sections : null;
  }

  function needsDeferredInsights(data) {
    if (data?.view === 'bill') return true;
    const deferred = deferredSections(data);
    return INSIGHTS_DEFER.some((section) => deferred.includes(section));
  }

  function normalizeDeferList(defer) {
    if (!Array.isArray(defer) || defer.length === 0) return [];
    return [...new Set(defer.filter(Boolean))].sort();
  }

  function deferFormatsMatch(a, b) {
    return deepEqual(normalizeDeferList(a), normalizeDeferList(b));
  }

  function supportedUsageDefer(defer) {
    if (!defer || window.DashboardApi?.supportsSessionGroupDeferral?.() !== false) return defer;
    const legacy = defer.filter((section) => section !== 'session_groups');
    return legacy.length > 0 ? legacy : null;
  }

  function selectUsageRequestFormat(request, isPoll, hasCommitted) {
    if (!isStagedRequest(request)) {
      const requestDefer = null;
      const formatMatches = Boolean(isPoll && hasCommitted && deferFormatsMatch(committedUsage.defer, requestDefer));
      const requestEtag = formatMatches ? committedUsage.etag : null;
      return { requestDefer, requestEtag, allowStale: formatMatches };
    }
    if (!isPoll || !hasCommitted) {
      return { requestDefer: supportedUsageDefer(BILL_DEFER), requestEtag: null, allowStale: false };
    }
    if (committedUsage.stagingSupported === false) {
      const requestDefer = committedUsage.defer;
      return { requestDefer, requestEtag: committedUsage.etag, allowStale: true };
    }
    const needsHeatmap = committedUsage.defer?.includes('heatmap');
    const requestedSections = insightsOpen ? committedUsage.defer : (needsHeatmap ? BILL_DEFER : INSIGHTS_DEFER);
    const requestDefer = supportedUsageDefer(requestedSections);
    const formatMatches = deferFormatsMatch(committedUsage.defer, requestDefer);
    const requestEtag = formatMatches ? committedUsage.etag : null;
    // Switching response formats hits a separate server cache entry that may hold an older bill.
    return { requestDefer, requestEtag, allowStale: formatMatches };
  }

  function activeFilterMatches(request) {
    return usageValidatorKey(request) === usageValidatorKey(state.requested);
  }

  function deepEqual(a, b) {
    if (Object.is(a, b)) return true;
    if (a === null || b === null || typeof a !== 'object' || typeof b !== 'object') return false;
    if (Array.isArray(a) !== Array.isArray(b)) return false;
    if (Array.isArray(a)) {
      if (a.length !== b.length) return false;
      for (let i = 0; i < a.length; i += 1) {
        if (!deepEqual(a[i], b[i])) return false;
      }
      return true;
    }
    const keysA = Object.keys(a);
    const keysB = Object.keys(b);
    if (keysA.length !== keysB.length) return false;
    for (let i = 0; i < keysA.length; i += 1) {
      const key = keysA[i];
      if (!Object.hasOwn(b, key) || !deepEqual(a[key], b[key])) return false;
    }
    return true;
  }

  // The comparison is a deferred stage, and the projections are run-rate extrapolations
  // from the server clock: stages fetched seconds apart drift them with identical usage.
  // Usage changes still show up in the summary/timeline fields compared alongside.
  const STAGE_VOLATILE_ANALYTICS = new Set([
    'comparison',
    'projected_30d_usd',
    'monthly_projection_usd',
    'projection_basis',
    'projection_days',
  ]);

  function analyticsWithoutVolatile(analytics, ignoreSessionGroups) {
    if (!analytics || typeof analytics !== 'object') return analytics;
    const copy = {};
    for (const key of Object.keys(analytics)) {
      if (STAGE_VOLATILE_ANALYTICS.has(key)) continue;
      if (ignoreSessionGroups && SESSION_GROUP_FIELDS.includes(key)) continue;
      copy[key] = analytics[key];
    }
    return copy;
  }

  const HEATMAP_FIELDS = ['heatmap_daily', 'heatmap_by_model', 'heatmap_by_tool', 'model_index'];

  function billSubsetMatches(committedData, nextData) {
    if (!committedData || !nextData) return false;
    for (const field of BILL_SUBSET_FIELDS) {
      if (!deepEqual(committedData[field], nextData[field])) return false;
    }
    const ignoreSessionGroups = deferredSections(committedData).includes('session_groups')
      || deferredSections(nextData).includes('session_groups');
    return deepEqual(
      analyticsWithoutVolatile(committedData.analytics, ignoreSessionGroups),
      analyticsWithoutVolatile(nextData.analytics, ignoreSessionGroups),
    );
  }

  function abortSecondaryUsageRequests() {
    cancelLandingDelay?.();
    if (stage2Controller) {
      stage2Controller.abort();
      stage2Controller = null;
    }
    if (insightsController) {
      insightsController.abort();
      insightsController = null;
    }
    insightsFetchState = null;
    if (window.DashboardRoutingSimulator && typeof window.DashboardRoutingSimulator.abortPending === 'function') {
      window.DashboardRoutingSimulator.abortPending();
    }
    if (window.DashboardApi && typeof window.DashboardApi.abortSecondaryRequests === 'function') {
      window.DashboardApi.abortSecondaryRequests();
    }
  }

  // Global Dashboard State
  const state = {
    // Replace the selection on change. In-flight requests and the visible
    // payload keep the exact filter values they started with.
    requested: { tool: 'all', timeRange: DEFAULT_TIME_RANGE, start: '', end: '' },
    customPending: false,
    customDraftTool: null,
    autoRefreshInterval: DEFAULT_REFRESH_INTERVAL_MS,
    refreshTimer: null,
    lastFetchAt: null,
    pendingRender: null,
    autoRefreshInFlight: false,
    pricingData: null,
    currentUsageData: null,
    // The query of the payload on screen; the Sessions tab pages through the same filters.
    appliedRequest: null,
    usageRequestGeneration: 0,
    activeUsageRequest: null,
  };

  // The drum register is the only odometer left.
  const odometers = {
    totalCost: null,
  };
  let initialMeterLoading = false;

  // DOM Elements cache
  const elements = {};

  function prefersReducedMotion() {
    return typeof window.matchMedia === 'function'
      && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  }

  /**
   * Initialize the drum register defensively
   */
  function initOdometers() {
    try {
      const el = document.getElementById('odo-total-cost');
      if (!el || typeof RollingOdometer === 'undefined') return;
      odometers.totalCost = new RollingOdometer({
        element: el,
        prefix: '$',
        decimals: 2,
        minIntegerDigits: 4,
        duration: 850,
      });
    } catch (err) {
      console.warn('Failed to initialize the register:', err);
    }
  }

  /* ------------------------------------------------------------- theme */

  function effectiveTheme() {
    return document.documentElement.getAttribute('data-theme') === 'light'
      ? 'light'
      : 'dark';
  }

  function syncThemeButton() {
    const btn = elements.themeToggle;
    if (!btn) return;
    const label = `Switch to ${effectiveTheme() === 'dark' ? 'light' : 'dark'} theme`;
    btn.setAttribute('aria-label', label);
    btn.title = label;
  }

  function toggleTheme() {
    const next = effectiveTheme() === 'dark' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', next);
    try {
      localStorage.setItem(THEME_KEY, next);
    } catch (err) {
      // Storage can be blocked; the choice still applies for this page view.
    }
    syncThemeButton();
    document.dispatchEvent(new CustomEvent('themechange'));
  }

  function setupTheme() {
    syncThemeButton();
    if (elements.themeToggle) elements.themeToggle.addEventListener('click', toggleTheme);
  }

  /* -------------------------------------------------------- range text */

  function formatRangeDay(iso) {
    const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(iso || ''));
    if (!match) return String(iso || '');
    const date = new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]));
    const sameYear = date.getFullYear() === new Date().getFullYear();
    return date.toLocaleDateString('en-US', sameYear
      ? { month: 'short', day: 'numeric' }
      : { month: 'short', day: 'numeric', year: 'numeric' });
  }

  /** Lower-case phrase for the register label ("past 30 days", "Sep 1 – Sep 12"). */
  function describeRange(range, start, end) {
    if (range === 'custom' && start) {
      return `${formatRangeDay(start)} – ${end ? formatRangeDay(end) : 'now'}`;
    }
    return RANGE_PHRASES[range] || 'selected range';
  }

  /** Title-case label for the insights window ("Past 30 days", "Sep 1 – Sep 12"). */
  function describeRangeLabel(range, start, end) {
    if (range === 'custom' && start) return describeRange(range, start, end);
    const option = elements.timeRangeSelect && Array.from(elements.timeRangeSelect.options)
      .find((item) => item.value === range);
    return option ? option.textContent : 'Selected range';
  }

  /* -------------------------------------------------------- sync badge */

  function setSyncState(mode, timeText) {
    const badge = elements.lastSyncedBadge;
    if (!badge) return;
    badge.dataset.state = mode;
    const text = badge.querySelector('.sync__text') || badge;
    const label = mode === 'loading' ? 'Updating…'
      : mode === 'error' ? 'Update failed' : `Updated ${timeText}`;
    if (text.textContent !== label) text.textContent = label;
  }

  function pulseLiveDot() {
    const dot = elements.lastSyncedBadge && elements.lastSyncedBadge.querySelector('.live-dot');
    if (!dot || prefersReducedMotion()) return;
    dot.classList.remove('is-pulsing');
    void dot.offsetWidth; // restart the one-shot animation
    dot.classList.add('is-pulsing');
  }

  /** Only the latest issued usage request owns data and status updates. */
  function isCurrentUsageRequest(generation) {
    return generation === state.usageRequestGeneration;
  }

  /** Fetch reference pricing without letting a superseded request change its badge. */
  async function fetchPricing(generation = state.usageRequestGeneration) {
    try {
      const pricingData = await window.DashboardApi.fetchPricing();
      if (!isCurrentUsageRequest(generation)) return;
      state.pricingData = pricingData;
      window.DashboardApi.updatePricingStatus(elements.pricingStatus, state.pricingData.__meta__ || {});
    } catch (e) {
      if (!isCurrentUsageRequest(generation)) return;
      console.warn('Failed to load pricing table:', e);
      window.DashboardApi.updatePricingStatus(elements.pricingStatus, { source: 'unavailable', stale: true, error: e.message });
    }
  }

  /** Apply the catalog returned alongside usage when the backend supports it. */
  function applyUsagePricing(data, generation) {
    const pricingData = data && data.pricing;
    const modelKeys = pricingData && typeof pricingData === 'object'
      ? Object.keys(pricingData).filter((key) => !key.startsWith('__'))
      : [];
    if (!isCurrentUsageRequest(generation)
      || !pricingData
      || typeof pricingData !== 'object'
      || Array.isArray(pricingData)
      || modelKeys.length === 0) {
      return false;
    }
    state.pricingData = pricingData;
    window.DashboardApi.updatePricingStatus(elements.pricingStatus, pricingData.__meta__ || {});
    return true;
  }

  function usageCalendarKey(timezone) {
    const now = new Date();
    try {
      // The heatmap uses today's date and the hourly chart shows the zone abbreviation.
      const day = new Intl.DateTimeFormat('en-CA', {
        timeZone: timezone || undefined,
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        timeZoneName: 'short',
      }).format(now);
      return `${now.getFullYear()}|${day}`;
    } catch {
      return `${now.toDateString()}|${now.getTimezoneOffset()}`;
    }
  }

  function markUsageSynced(timezone) {
    const synced = window.DashboardUtils.formatDateTime(new Date().toISOString(), timezone);
    const timeStr = synced.includes(' ') ? synced.slice(11, 16) : synced;
    setSyncState('ok', timeStr);
    pulseLiveDot();
  }

  function buildRenderContext(request, boot = false) {
    return {
      boot,
      queryKey: JSON.stringify([request.tool, request.timeRange, request.start, request.end]),
      tool: request.tool,
      timeRange: request.timeRange,
    };
  }

  function insightsSectionState(data, section) {
    if (data?.view === 'bill' || deferredSections(data).includes(section)) {
      return deferredErrors.insights ? 'error' : 'loading';
    }
    return 'ready';
  }

  function heatmapCtx(ctx, data) {
    const deferred = deferredSections(data).includes('heatmap');
    return {
      ...ctx,
      heatmapDeferred: deferred,
      heatmapFailed: deferred && deferredErrors.heatmap,
    };
  }

  function buildAnalyticsContext(data, request) {
    const rangeLabel = describeRangeLabel(request.timeRange, request.start, request.end);
    const timezoneSuffix = data.timezone ? ` (${data.timezone})` : '';
    return {
      analyticsWindowBadge: elements.analyticsWindowBadge,
      analyticsCallCount: elements.analyticsCallCount,
      analyticsAvgCost: elements.analyticsAvgCost,
      analyticsAvgTokens: elements.analyticsAvgTokens,
      analyticsMonthlyProjection: elements.analyticsMonthlyProjection,
      analyticsProjectionBasis: elements.analyticsProjectionBasis,
      analyticsPeakDayCost: elements.analyticsPeakDayCost,
      analyticsPeakDayDetail: elements.analyticsPeakDayDetail,
      analyticsActiveDays: elements.analyticsActiveDays,
      topSessionsTableBody: elements.topSessionsTableBody,
      comparisonSubtitle: elements.comparisonSubtitle,
      comparisonContent: elements.comparisonContent,
      driversSubtitle: elements.driversSubtitle,
      driversContent: elements.driversContent,
      models: data.models || [],
      selectedRangeLabel: `${rangeLabel}${timezoneSuffix}`,
      timezone: data.timezone || '',
      comparisonState: insightsSectionState(data, 'comparison'),
      sessionGroupsState: insightsSectionState(data, 'session_groups'),
    };
  }

  function patchHeatmapConsumers(data, request) {
    const ctx = buildRenderContext(request, false);
    const hmCtx = heatmapCtx(ctx, data);
    if (window.DashboardCharts && typeof window.DashboardCharts.updateHeatmap === 'function') {
      try {
        window.DashboardCharts.updateHeatmap(data, hmCtx);
      } catch (chartErr) {
        console.error('Failed to render heatmap:', chartErr);
      }
    }
    if (window.DashboardSkyline && typeof window.DashboardSkyline.update === 'function') {
      try {
        window.DashboardSkyline.update(data, hmCtx);
      } catch (featureErr) {
        console.error('Failed to update skyline:', featureErr);
      }
    }
    if (window.DashboardLinked && typeof window.DashboardLinked.update === 'function') {
      try {
        window.DashboardLinked.update(data, ctx);
      } catch (featureErr) {
        console.error('Failed to update linked views:', featureErr);
      }
    }
  }

  function patchInsightsConsumers(data, request, { comparison = true, sessionGroups = true } = {}) {
    const renderer = window.DashboardAnalytics;
    if (!renderer) return;
    const analytics = data.analytics || {};
    const ctx = buildAnalyticsContext(data, request);
    if (comparison && typeof renderer.updateComparison === 'function') {
      renderer.updateComparison(analytics, ctx);
    }
    if (sessionGroups && typeof renderer.updateSessionGroups === 'function') {
      renderer.updateSessionGroups(analytics, ctx);
    }
  }

  function patchSessionGroups(patched, data) {
    const deferred = deferredSections(data).includes('session_groups');
    if (deferred === deferredSections(patched).includes('session_groups')) return false;
    const analytics = { ...patched.analytics };
    for (const field of SESSION_GROUP_FIELDS) {
      if (!deferred && data.analytics && Object.hasOwn(data.analytics, field)) {
        analytics[field] = data.analytics[field];
      } else {
        delete analytics[field];
      }
    }
    patched.analytics = analytics;
    return true;
  }

  async function applyFullFallbackPayload(data, request, generation, etag, signal) {
    const snapshotId = committedSnapshotId;
    const hasUsagePricing = applyUsagePricing(data, generation);
    if (!hasUsagePricing) {
      await fetchPricing(generation);
    }
    if (signal?.aborted || !isCurrentUsageRequest(generation)
      || !activeFilterMatches(request) || snapshotId !== committedSnapshotId) return;
    state.lastFetchAt = Date.now();
    if (!PageActivity.isActive()) {
      state.pendingRender = {
        data, request, hasUsagePricing, isUserInitiated: false,
        etag: etag || null, stagingSupported: true, generation,
      };
      return;
    }
    state.pendingRender = null;
    const completesInitialBill = state.currentUsageData?.view === 'bill'
      && sessionsView.scopeKey === sessionsScopeKey(request);
    renderUsagePayload(data, request, hasUsagePricing, false, etag || null, true);
    setupAutoRefresh();
    if (!completesInitialBill) refreshSessionsAfterUsage();
    if (insightsOpen && needsDeferredInsights(data)) {
      loadDeferredInsights(generation, request).catch((err) => console.error('Error loading Insights:', err));
    }
  }

  function waitForRetry(delayMs, signal) {
    return new Promise((resolve) => {
      if (signal.aborted) {
        resolve(false);
        return;
      }
      const onAbort = () => {
        clearTimeout(timerId);
        resolve(false);
      };
      function onStage2Retry() {
        signal.removeEventListener('abort', onAbort);
        resolve(true);
      }
      const timerId = setTimeout(onStage2Retry, delayMs);
      signal.addEventListener('abort', onAbort, { once: true });
    });
  }

  async function requestStage2UsageAttempt(request, parentSignal) {
    const attemptController = new AbortController();
    let timedOut = false;
    const onParentAbort = () => attemptController.abort();
    if (parentSignal.aborted) {
      attemptController.abort();
    } else {
      parentSignal.addEventListener('abort', onParentAbort, { once: true });
    }
    function onStage2Timeout() {
      timedOut = true;
      attemptController.abort();
    }
    const timeoutId = setTimeout(onStage2Timeout, STAGE2_TIMEOUT_MS);
    try {
      const result = await window.DashboardApi.requestUsageStage(
        request.tool,
        request.timeRange,
        { start: request.start, end: request.end },
        {
          view: USAGE_VIEW,
          includeWindowBounds: false,
          defer: supportedUsageDefer(INSIGHTS_DEFER),
          signal: attemptController.signal,
        },
      );
      if (result.status === 'aborted' && timedOut && !parentSignal.aborted) {
        const err = new Error('Dashboard details request timed out');
        err.isTimeout = true;
        throw err;
      }
      return result;
    } catch (err) {
      if (err && err.name === 'AbortError' && timedOut && !parentSignal.aborted) {
        const timeoutErr = new Error('Dashboard details request timed out');
        timeoutErr.isTimeout = true;
        throw timeoutErr;
      }
      throw err;
    } finally {
      clearTimeout(timeoutId);
      parentSignal.removeEventListener('abort', onParentAbort);
    }
  }

  function isMonthlyProjection(analytics, request) {
    const basis = analytics && typeof analytics.projection_basis === 'string'
      ? analytics.projection_basis.trim()
      : '';
    if (basis) return basis === 'current_month_run_rate';
    return Boolean(request && request.timeRange === 'month');
  }

  function projectionAmount(analytics, request) {
    if (!analytics || typeof analytics !== 'object') return 0;
    const raw = isMonthlyProjection(analytics, request)
      ? (analytics.monthly_projection_usd ?? analytics.projected_30d_usd)
      : (analytics.projected_30d_usd ?? analytics.monthly_projection_usd);
    const parsed = Number(raw);
    return Number.isFinite(parsed) ? parsed : 0;
  }

  // Mirrors PROJECTION_LABELS / projectionBasisLabel in analytics.js (not exported).
  const ANALYTICS_PROJECTION_PREFIXES = {
    all_run_rate: 'All-time daily average',
    current_month_run_rate: 'Current-month daily average',
    custom_run_rate: 'Selected-range daily average',
    '30d_run_rate': '30-day daily average',
    '7d_run_rate': '7-day daily average',
    '24h_run_rate': '24-hour daily average',
    today_run_rate: "Today's daily average",
  };

  function analyticsProjectionBasisLabel(basis, projectionDays, request) {
    const prefix = ANALYTICS_PROJECTION_PREFIXES[basis] || 'Filter daily average';
    const isMonthly = basis ? basis === 'current_month_run_rate' : Boolean(request && request.timeRange === 'month');
    const parsedDays = Number(projectionDays);
    const days = isMonthly && Number.isFinite(parsedDays) && parsedDays > 0
      ? (Number.isInteger(parsedDays) ? parsedDays : Number(parsedDays.toFixed(1)))
      : 30;
    return `${prefix} × ${days}`;
  }

  function syncAnalyticsProjection(analytics, request) {
    const details = analytics && typeof analytics === 'object' ? analytics : {};
    const { formatUsd } = window.DashboardUtils;
    if (elements.analyticsMonthlyProjection) {
      const amount = projectionAmount(details, request);
      const precision = Math.abs(amount) >= 1 ? 2 : 4;
      elements.analyticsMonthlyProjection.textContent = formatUsd(amount, precision);
    }
    if (elements.analyticsProjectionBasis) {
      elements.analyticsProjectionBasis.textContent = analyticsProjectionBasisLabel(
        details.projection_basis,
        details.projection_days,
        request,
      );
    }
  }

  /** Apply follow-up run-rate projections to patched state and DOM before committing an ETag. */
  function patchProjection(patched, nextData, request) {
    const nextAnalytics = nextData && typeof nextData.analytics === 'object' ? nextData.analytics : null;
    if (!nextAnalytics) return;
    const hasProjected30d = Object.hasOwn(nextAnalytics, 'projected_30d_usd');
    const hasMonthly = Object.hasOwn(nextAnalytics, 'monthly_projection_usd');
    const hasBasis = Object.hasOwn(nextAnalytics, 'projection_basis');
    const hasDays = Object.hasOwn(nextAnalytics, 'projection_days');
    if (!hasProjected30d && !hasMonthly && !hasBasis && !hasDays) return;

    const currentAnalytics = patched.analytics && typeof patched.analytics === 'object' ? patched.analytics : {};
    const updatedAnalytics = { ...currentAnalytics };
    if (hasProjected30d || hasMonthly) {
      if (hasProjected30d) updatedAnalytics.projected_30d_usd = nextAnalytics.projected_30d_usd;
      else delete updatedAnalytics.projected_30d_usd;
      if (hasMonthly) updatedAnalytics.monthly_projection_usd = nextAnalytics.monthly_projection_usd;
      else delete updatedAnalytics.monthly_projection_usd;
    }
    if (hasBasis) {
      updatedAnalytics.projection_basis = nextAnalytics.projection_basis;
    }
    if (hasDays) {
      updatedAnalytics.projection_days = nextAnalytics.projection_days;
    } else if (hasBasis && nextAnalytics.projection_basis !== 'current_month_run_rate') {
      delete updatedAnalytics.projection_days;
    }
    patched.analytics = updatedAnalytics;

    if (hasProjected30d || hasMonthly || hasBasis) {
      const amount = projectionAmount(updatedAnalytics, request);
      const { formatUsd } = window.DashboardUtils;
      if (elements.readoutBurn) {
        elements.readoutBurn.textContent = formatUsd(amount, 2);
      }
      if (elements.analyticsMonthlyProjection) {
        const precision = Math.abs(amount) >= 1 ? 2 : 4;
        elements.analyticsMonthlyProjection.textContent = formatUsd(amount, precision);
      }
    }
    if (hasBasis || hasDays) {
      if (hasBasis && elements.cardBurnSubtext) {
        const unpricedCount = Number(patched.summary && patched.summary.unpriced_model_count);
        const burnSub = projectionSubtext(updatedAnalytics.projection_basis);
        elements.cardBurnSubtext.textContent = (Number.isFinite(unpricedCount) && unpricedCount > 0)
          ? `${burnSub}, partial cost`
          : burnSub;
      }
      if (elements.analyticsProjectionBasis) {
        elements.analyticsProjectionBasis.textContent = analyticsProjectionBasisLabel(
          updatedAnalytics.projection_basis,
          updatedAnalytics.projection_days,
          request,
        );
      }
    }
  }

  async function runStage2Usage(generation, request) {
    if (!isCurrentUsageRequest(generation) || !activeFilterMatches(request)) return;
    if (!window.DashboardApi || typeof window.DashboardApi.requestUsageStage !== 'function') return;
    const visuals = loadVisualizations();
    const snapshotId = committedSnapshotId;
    const isBillView = state.currentUsageData?.view === 'bill';
    if (!isBillView && !deferredSections(state.currentUsageData).includes('heatmap')) return;
    if (deferredErrors.heatmap && state.currentUsageData) {
      deferredErrors.heatmap = false;
      patchHeatmapConsumers(state.currentUsageData, request);
    }
    if (stage2Controller) stage2Controller.abort();
    if (isBillView) setBillModelStatus('Loading models…');
    const controller = new AbortController();
    stage2Controller = controller;
    let lastError = null;
    try {
      for (let attempt = 0; attempt <= STAGE2_MAX_RETRIES; attempt += 1) {
        if (controller.signal.aborted || !isCurrentUsageRequest(generation) || !activeFilterMatches(request) || snapshotId !== committedSnapshotId) return;
        if (!isBillView && !deferredSections(state.currentUsageData).includes('heatmap')) return;

        try {
          const result = await requestStage2UsageAttempt(request, controller.signal);
          await visuals;
          if (controller.signal.aborted || !isCurrentUsageRequest(generation) || !activeFilterMatches(request) || snapshotId !== committedSnapshotId) return;
          if (result.status !== 'ok') return;
          if (!isBillView && !deferredSections(state.currentUsageData).includes('heatmap')) return;

          const data = result.data;
          if (!isBillView && billSubsetMatches(state.currentUsageData, data)) {
            const patched = {
              ...state.currentUsageData,
              heatmap_daily: data.heatmap_daily,
              heatmap_by_model: data.heatmap_by_model,
              heatmap_by_tool: data.heatmap_by_tool,
              model_index: data.model_index,
            };
            const comparisonResolved = !deferredSections(data).includes('comparison')
              && data.analytics
              && data.analytics.comparison !== undefined;
            if (comparisonResolved) {
              patched.analytics = {
                ...(state.currentUsageData.analytics || {}),
                comparison: data.analytics.comparison,
              };
            }
            const sessionGroupsChanged = patchSessionGroups(patched, data);
            patchProjection(patched, data, request);
            if (Array.isArray(data.deferred) && data.deferred.length > 0) {
              patched.deferred = data.deferred;
            } else {
              delete patched.deferred;
            }
            deferredErrors.heatmap = false;
            if (!needsDeferredInsights(patched)) deferredErrors.insights = false;
            state.currentUsageData = patched;
            if (lastUsageRender) lastUsageRender = { ...lastUsageRender, data: patched };
            committedUsage = {
              key: usageValidatorKey(request),
              etag: result.etag || null,
              defer: committedDeferForData(patched),
              stagingSupported: true,
            };
            patchHeatmapConsumers(patched, request);
            if (comparisonResolved || sessionGroupsChanged) {
              patchInsightsConsumers(patched, request, {
                comparison: comparisonResolved,
                sessionGroups: sessionGroupsChanged,
              });
            }
          } else {
            await applyFullFallbackPayload(data, request, generation, result.etag || null, controller.signal);
          }
          return;
        } catch (err) {
          if (
            (err && err.name === 'AbortError')
            || controller.signal.aborted
            || !isCurrentUsageRequest(generation)
            || !activeFilterMatches(request)
            || snapshotId !== committedSnapshotId
          ) {
            return;
          }
          lastError = err;
          if (attempt < STAGE2_MAX_RETRIES) {
            const delay = STAGE2_RETRY_DELAYS_MS[attempt]
              ?? STAGE2_RETRY_DELAYS_MS[STAGE2_RETRY_DELAYS_MS.length - 1];
            const shouldContinue = await waitForRetry(delay, controller.signal);
            if (!shouldContinue) return;
          }
        }
      }

      if (controller.signal.aborted || !isCurrentUsageRequest(generation) || !activeFilterMatches(request) || snapshotId !== committedSnapshotId) return;
      if (isBillView) {
        console.warn('Failed to fetch dashboard details:', lastError);
        setBillModelStatus('Models unavailable');
        setSyncState('error');
        window.DashboardUtils.showToast("Couldn't load dashboard details. Refresh to retry.", 'error');
        return;
      }
      console.warn('Failed to fetch stage-2 heatmap:', lastError);
      deferredErrors.heatmap = true;
      if (state.currentUsageData) patchHeatmapConsumers(state.currentUsageData, request);
    } finally {
      if (stage2Controller === controller) stage2Controller = null;
    }
  }

  function insightsSnapshotIsCurrent(fetchState) {
    // In the bill's generation, only its details response can replace it before Insights completes.
    return committedSnapshotId === fetchState.snapshotId
      || (fetchState.startedFromBill && committedSnapshotId === fetchState.snapshotId + 1);
  }

  async function loadDeferredInsights(generation, request) {
    if (!request || !isCurrentUsageRequest(generation) || !activeFilterMatches(request)) return;
    if (!needsDeferredInsights(state.currentUsageData)) return;
    if (!window.DashboardApi || typeof window.DashboardApi.requestUsageStage !== 'function') return;
    const requestKey = usageValidatorKey(request);
    const snapshotId = committedSnapshotId;
    const startedFromBill = state.currentUsageData.view === 'bill';
    if (
      insightsFetchState
      && insightsFetchState.generation === generation
      && insightsFetchState.key === requestKey
      && insightsSnapshotIsCurrent(insightsFetchState)
    ) {
      return;
    }
    if (startedFromBill || deferredErrors.insights) {
      deferredErrors.insights = false;
      patchInsightsConsumers(state.currentUsageData, request);
    }
    if (insightsController) insightsController.abort();
    const controller = new AbortController();
    insightsController = controller;
    const fetchState = { generation, key: requestKey, snapshotId, startedFromBill };
    insightsFetchState = fetchState;
    try {
      const result = await window.DashboardApi.requestUsageStage(
        request.tool,
        request.timeRange,
        { start: request.start, end: request.end },
        {
          view: USAGE_VIEW,
          includeWindowBounds: false,
          defer: null,
          signal: controller.signal,
        },
      );
      if (
        controller.signal.aborted
        || !insightsOpen
        || !isCurrentUsageRequest(generation)
        || !activeFilterMatches(request)
        || !insightsSnapshotIsCurrent(fetchState)
      ) {
        return;
      }
      if (result.status !== 'ok') return;

      const data = result.data;
      const canPatch = state.currentUsageData.view !== 'bill'
        && billSubsetMatches(state.currentUsageData, data);
      if (snapshotId !== committedSnapshotId && !canPatch) {
        // Details committed a different snapshot. Fetch Insights for that snapshot.
        insightsFetchState = null;
        return loadDeferredInsights(generation, request);
      }

      // The full Insights response supersedes any in-flight details request.
      if (stage2Controller) {
        stage2Controller.abort();
        stage2Controller = null;
      }
      if (canPatch) {
        const needsHeatmap = deferredSections(state.currentUsageData).includes('heatmap');
        // A full response carries the heatmap; take it whenever present so the committed
        // (full) representation and ETag never outlive a stale calendar.
        const heatmapIncluded = !deferredSections(data).includes('heatmap') && Array.isArray(data.heatmap_daily);
        const heatmapChanged = heatmapIncluded && HEATMAP_FIELDS.some(
          (field) => !deepEqual(state.currentUsageData[field], data[field]),
        );
        const patched = {
          ...state.currentUsageData,
          analytics: {
            ...(state.currentUsageData.analytics || {}),
            comparison: data.analytics ? data.analytics.comparison : null,
          },
        };
        const sessionGroupsChanged = patchSessionGroups(patched, data);
        patchProjection(patched, data, request);
        if (heatmapIncluded) {
          for (const field of HEATMAP_FIELDS) patched[field] = data[field];
        }
        const deferredRemaining = Array.isArray(data.deferred) ? [...data.deferred] : [];
        if (needsHeatmap && !heatmapIncluded && !deferredRemaining.includes('heatmap')) {
          deferredRemaining.push('heatmap');
        }
        if (deferredRemaining.length > 0) {
          patched.deferred = deferredRemaining;
        } else {
          delete patched.deferred;
        }
        deferredErrors.insights = false;
        state.currentUsageData = patched;
        if (lastUsageRender) lastUsageRender = { ...lastUsageRender, data: patched };
        committedUsage = {
          key: requestKey,
          etag: result.etag || null,
          defer: committedDeferForData(patched),
          stagingSupported: true,
        };
        if (needsHeatmap || heatmapChanged) {
          deferredErrors.heatmap = false;
          patchHeatmapConsumers(patched, request);
        }
        patchInsightsConsumers(patched, request, { sessionGroups: sessionGroupsChanged });
      } else {
        // This full response now owns dashboard completion, even if Insights closes.
        await loadVisualizations();
        await applyFullFallbackPayload(data, request, generation, result.etag || null);
      }
    } catch (err) {
      if (
        controller.signal.aborted
        || (err && err.name === 'AbortError')
        || !isCurrentUsageRequest(generation)
        || !activeFilterMatches(request)
        || !insightsSnapshotIsCurrent(fetchState)
      ) {
        return;
      }
      console.warn('Failed to fetch Insights:', err);
      deferredErrors.insights = true;
      if (state.currentUsageData) patchInsightsConsumers(state.currentUsageData, request);
    } finally {
      if (insightsController === controller) {
        insightsController = null;
        insightsFetchState = null;
      }
    }
  }

  function setInsightsOpen(open) {
    const next = Boolean(open);
    if (insightsOpen === next) return;
    insightsOpen = next;
    if (window.DashboardRoutingSimulator && typeof window.DashboardRoutingSimulator.setInsightsOpen === 'function') {
      window.DashboardRoutingSimulator.setInsightsOpen(next);
    }
    if (!next) {
      if (insightsController) {
        insightsController.abort();
        insightsController = null;
      }
      insightsFetchState = null;
      return;
    }
    if (!state.appliedRequest || !state.currentUsageData) return;
    // Wait for an in-flight refresh or pending render to commit its bill snapshot.
    if (state.activeUsageRequest !== null || state.pendingRender) return;
    if (needsDeferredInsights(state.currentUsageData)) {
      loadDeferredInsights(state.usageRequestGeneration, state.appliedRequest)
        .catch((err) => console.error('Error loading Insights:', err));
    }
  }

  /** Start any deferred usage sections still missing from data. */
  function loadDeferredSections(data, generation, request) {
    const remaining = deferredSections(data);
    if (insightsOpen && needsDeferredInsights(data)) {
      loadDeferredInsights(generation, request)
        .catch((err) => console.error('Error loading Insights:', err));
    }
    if (data.view === 'bill' || remaining.includes('heatmap')) {
      return runStage2Usage(generation, request);
    }
    return Promise.resolve();
  }

  /**
   * A failed or skipped poll leaves any in-flight deferred fetch on a stale generation (its
   * response is discarded). Relaunch whatever the committed data still lacks, under the
   * current generation. loadDeferredInsights/runStage2Usage abort and replace older
   * requests, so at most one of each stays in flight.
   */
  function resumeDeferredSections(generation) {
    const request = state.appliedRequest;
    if (!request || !state.currentUsageData || !isCurrentUsageRequest(generation)
      || !activeFilterMatches(request)) {
      return;
    }
    if (hasRenderedOnce && state.currentUsageData.view !== 'bill') {
      updateRoutingSimulatorScope(request);
    }
    loadDeferredSections(state.currentUsageData, generation, request)
      .catch((err) => console.error('Error resuming deferred sections:', err));
  }

  function updateRoutingSimulatorScope(request, usageChanged = false) {
    if (window.DashboardRoutingSimulator && typeof window.DashboardRoutingSimulator.setScope === 'function') {
      try {
        window.DashboardRoutingSimulator.setScope(request, usageChanged);
      } catch (featureErr) {
        console.error('Failed to update routing simulator:', featureErr);
      }
    }
  }

  /**
   * Fetch usage data from /api/usage?tool=...&time_range=...[&start=...&end=...]
   * @param {boolean} [isUserInitiated=false]
   * @param {boolean} [allowInactiveRender=false]
   * @param {boolean} [isPoll=false] scheduled auto-refresh: send allow_stale and the committed ETag
   */
  async function fetchUsageData(isUserInitiated = false, allowInactiveRender = false, isPoll = false) {
    if (state.customPending) {
      if (isUserInitiated) {
        window.DashboardUtils.showToast('Apply a custom date range before refreshing.', 'info');
      }
      return;
    }
    if (isUserInitiated) {
      if (initialMeterLoading) {
        odometers.totalCost.stopLoading();
        initialMeterLoading = false;
      }
      state.pendingRender = null;
      abortSecondaryUsageRequests();
    }

    // A skipped poll must not supersede the request whose result is still pending.
    // Keep the guard through pricing and rendering, while user requests may abort it.
    if (!isUserInitiated && state.activeUsageRequest !== null) return;

    const generation = ++state.usageRequestGeneration;
    state.activeUsageRequest = generation;
    const request = state.requested;
    const requestKey = usageValidatorKey(request);
    const hasCommitted = Boolean(committedUsage && committedUsage.key === requestKey);
    const { requestDefer, requestEtag, allowStale } = selectUsageRequestFormat(request, isPoll, hasCommitted);

    const refreshIcon = elements.refreshBtn ? elements.refreshBtn.querySelector('.refresh-icon') : null;
    if (refreshIcon) {
      refreshIcon.classList.remove('spin');
      void refreshIcon.getBoundingClientRect(); // restart the rotation
      refreshIcon.classList.add('spin');
    }
    setSyncState('loading');
    if (state.currentUsageData?.view === 'bill') setBillModelStatus('Loading models…');

    try {
      let result;
      if (generation === 1 && !isUserInitiated && !isPoll
        && request.tool === 'all' && request.timeRange === DEFAULT_TIME_RANGE
        && typeof window.DashboardApi.requestMonthBill === 'function') {
        window.addEventListener('scroll', requestLandingDetails, { passive: true, once: true });
        try {
          result = await window.DashboardApi.requestMonthBill();
        } catch {
          // Pages left open during a server downgrade can still request the staged summary.
        }
        if (!isCurrentUsageRequest(generation)) return;
        if (result?.status === 'ok' && result.data.view === 'bill') {
          renderMonthBill(result.data, request);
          setupAutoRefresh();
          const first = result.data;
          const followUp = () => {
            if (first !== state.currentUsageData || !isCurrentUsageRequest(generation) || !activeFilterMatches(request)) return;
            loadDeferredSections(first, generation, request)
              .catch((err) => console.error('Error fetching deferred usage sections:', err));
          };
          if (first.landing && !detailsRequested && !window.scrollY) {
            const cancel = () => {
              window.clearTimeout(timer);
              window.removeEventListener('scroll', requestLandingDetails);
              if (cancelLandingDelay === cancel) cancelLandingDelay = null;
              if (loadLandingDetails === load) loadLandingDetails = null;
            };
            const load = () => {
              cancel();
              followUp();
            };
            const timer = window.setTimeout(load, 500);
            cancelLandingDelay = cancel;
            loadLandingDetails = load;
          } else {
            followUp();
          }
          return;
        }
      }

      result ??= await window.DashboardApi.requestUsage(
        request.tool,
        request.timeRange,
        isUserInitiated,
        { start: request.start, end: request.end },
        {
          allowStale,
          etag: requestEtag,
          view: USAGE_VIEW,
          includeWindowBounds: false,
          defer: requestDefer,
        },
      );
      if (!isCurrentUsageRequest(generation)) return;
      if (result.status === 'not-modified') {
        // The committed render is still current: no decode, pricing or redraw.
        state.lastFetchAt = Date.now();
        state.pendingRender = null;
        if (lastUsageRender && committedUsage) {
          const data = lastUsageRender.data;
          const calendarKey = usageCalendarKey(data.timezone);
          if (lastUsageRender.calendarKey !== calendarKey) {
            // The day rolled over: redraw the cached payload so date-based views refresh.
            if (PageActivity.isActive() || allowInactiveRender) {
              renderUsagePayload(
                data, request, true, false, committedUsage.etag, committedUsage.stagingSupported,
              );
            }
          } else {
            markUsageSynced(data.timezone || '');
          }
          setupAutoRefresh();
          loadDeferredSections(data, generation, request)
            .catch((err) => console.error('Error fetching deferred usage sections:', err));
        } else {
          markUsageSynced('');
          setupAutoRefresh();
        }
        return;
      }
      if (result.status !== 'ok') {
        if (initialMeterLoading) {
          odometers.totalCost.stopLoading();
          initialMeterLoading = false;
        }
        // 'skipped' (background poll while fetching) or 'aborted'
        // (superseded by a newer user-initiated fetch): silently exit.
        resumeDeferredSections(generation);
        return;
      }

      const data = result.data;
      await loadVisualizations();
      if (!isCurrentUsageRequest(generation)) return;
      const hasUsagePricing = applyUsagePricing(data, generation);
      if (!hasUsagePricing) {
        // Older servers still expose /api/pricing as a separate endpoint.
        await fetchPricing(generation);
      }

      if (!isCurrentUsageRequest(generation)) return;

      const requestedStagedDefer = Array.isArray(requestDefer) && requestDefer.length > 0;
      const stagingSupported = requestedStagedDefer
        ? deferredSections(data).length > 0
        : Boolean(hasCommitted && committedUsage.stagingSupported);

      state.lastFetchAt = Date.now();
      if (!isUserInitiated && !allowInactiveRender && !PageActivity.isActive()) {
        state.pendingRender = {
          data, request, hasUsagePricing, isUserInitiated,
          etag: result.etag || null, stagingSupported, generation,
        };
        return;
      }
      state.pendingRender = null;
      renderUsagePayload(data, request, hasUsagePricing, isUserInitiated, result.etag || null, stagingSupported);
      setupAutoRefresh();
      refreshSessionsAfterUsage();

      loadDeferredSections(data, generation, request)
        .catch((err) => console.error('Error fetching deferred usage sections:', err));
    } catch (err) {
      if (!isCurrentUsageRequest(generation)) return;
      if (initialMeterLoading) {
        odometers.totalCost.stopLoading();
        initialMeterLoading = false;
      }
      restoreAppliedFilters();
      console.warn('Failed to fetch usage metrics:', err);
      // Keep the pricing badge useful on first launch if usage itself failed.
      if (!state.pricingData) await fetchPricing(generation);
      if (!isCurrentUsageRequest(generation)) return;
      const errorMessage = err && typeof err.message === 'string' && err.message.trim()
        ? err.message
        : "Couldn't load usage data. Check that the server is running, then refresh.";
      window.DashboardUtils.showToast(errorMessage, 'error');
      setSyncState('error');
      resumeDeferredSections(generation);
    } finally {
      if (state.activeUsageRequest === generation) state.activeUsageRequest = null;
    }
  }

  function setBillModelStatus(message) {
    const labels = state.currentUsageData?.landing
      ? [elements.modelsCountBadge] : [elements.modelsCountBadge, elements.cardHaikuSubtext];
    for (const element of labels) {
      if (element) element.textContent = message;
    }
  }

  function renderMonthBill(data, request) {
    state.lastFetchAt = Date.now();
    state.appliedRequest = request;
    state.currentUsageData = data;
    committedSnapshotId += 1;
    resetSessionsScopeIfChanged(request);
    updateStoreHealth(data.store);
    updateMeter(data.summary || {}, data.analytics || {}, request, { immediate: true });
    if (data.landing && Array.isArray(data.landing.models)) {
      const top = { ...data, ...data.landing };
      if (elements.storeHealthBanner?.hidden !== false) {
        window.DashboardReceipt?.update(top, buildRenderContext(request, false));
      }
      window.DashboardSparklines?.update(top);
    }
    updateSessionsBadgeFromSummary(data.summary || {});
    markUsageSynced(data.timezone || '');
    refreshSessionsAfterUsage();
  }

  function renderUsagePayload(
    data,
    request,
    hasUsagePricing,
    isUserInitiated,
    etag = null,
    stagingSupported = false,
  ) {
    const ctx = buildRenderContext(request, !hasRenderedOnce);
    state.appliedRequest = request;
    resetSessionsScopeIfChanged(request);
    updateStoreHealth(data.store);
    deferredErrors.heatmap = false;
    deferredErrors.insights = false;
    // Keep badges and calendar labels current even when the data is unchanged.
    const calendarKey = usageCalendarKey(data.timezone);
    const committedDefer = committedDeferForData(data);
    const resolvedStaging = Boolean(stagingSupported || committedDefer !== null);
    if (!isUserInitiated && hasUsagePricing && lastUsageRender?.data === data
      && lastUsageRender.queryKey === ctx.queryKey && lastUsageRender.calendarKey === calendarKey) {
      markUsageSynced(data.timezone || '');
      committedUsage = {
        key: usageValidatorKey(request),
        etag: etag || null,
        defer: committedDefer,
        stagingSupported: resolvedStaging,
      };
      return;
    }

    const previousData = state.currentUsageData;
    const usageChanged = Boolean(previousData && (
      !deepEqual(previousData.summary, data.summary)
      || !deepEqual(previousData.models, data.models)
      || (request.timeRange === 'today' && previousData.timeline?.[0]?.date !== data.timeline?.[0]?.date)
    ));
    const initialBill = previousData?.view === 'bill' ? previousData : null;
    lastUsageRender = null;
    committedUsage = null;
    committedSnapshotId += 1;
    state.currentUsageData = data;

    // Update UI components
    updateMeter(data.summary || {}, data.analytics || {}, request, {
      boot: ctx.boot && !initialBill,
      previousSummary: initialBill?.summary,
    });
    markUsageSynced(data.timezone || '');
    window.DashboardAnalytics.updateAnalytics(
      data.analytics || {},
      data.summary || {},
      buildAnalyticsContext(data, request),
    );
    syncAnalyticsProjection(data.analytics || {}, request);
    updateSessionsBadgeFromSummary(data.summary || {});
    window.DashboardTables.renderModelLedger(data.models || [], elements.modelLedger);
    window.DashboardTables.renderModelTable(data.models || [], {
      tbody: elements.modelsTableBody,
      countBadge: elements.modelsCountBadge,
      pricingData: state.pricingData,
      unpricedBanner: elements.unpricedBanner,
    });
    const hmCtx = heatmapCtx(ctx, data);
    try {
      window.DashboardCharts.updateCharts(data, hmCtx);
    } catch (chartErr) {
      // A chart failure must not take down the meter, ledger and tables.
      console.error('Failed to render charts:', chartErr);
    }

    if (window.DashboardMilestones && typeof window.DashboardMilestones.update === 'function') {
      try {
        window.DashboardMilestones.update(data, ctx);
      } catch (featureErr) {
        console.error('Failed to update milestones:', featureErr);
      }
    }
    if (window.DashboardReceipt && typeof window.DashboardReceipt.update === 'function') {
      try {
        window.DashboardReceipt.update(data, ctx);
        if (elements.storeHealthBanner && !elements.storeHealthBanner.hidden) {
          const receipt = document.getElementById('receipt');
          if (receipt) receipt.hidden = true;
        }
      } catch (featureErr) {
        console.error('Failed to update receipt:', featureErr);
      }
    }
    if (window.DashboardSkyline && typeof window.DashboardSkyline.update === 'function') {
      try {
        window.DashboardSkyline.update(data, hmCtx);
      } catch (featureErr) {
        console.error('Failed to update skyline:', featureErr);
      }
    }
    if (window.DashboardLinked && typeof window.DashboardLinked.update === 'function') {
      try {
        window.DashboardLinked.update(data, ctx);
      } catch (featureErr) {
        console.error('Failed to update linked views:', featureErr);
      }
    }
    updateRoutingSimulatorScope(request, usageChanged);

    hasRenderedOnce = true;
    lastUsageRender = { data, queryKey: ctx.queryKey, calendarKey };
    committedUsage = {
      key: usageValidatorKey(request),
      etag: etag || null,
      defer: committedDefer,
      stagingSupported: resolvedStaging,
    };
  }

  /* -------------------------------------------------- meter and readout */

  function updateStoreHealth(store) {
    const { toolDotHtml, toolLabel, relativeTime } = window.DashboardUtils;
    const now = Date.now();
    if (elements.captureStatus) {
      elements.captureStatus.replaceChildren();
      Object.entries((store && store.providers) || {}).forEach(([provider, details]) => {
        if (!(details.sessions > 0)) return;
        const timestamp = details.last_write_at;
        const parsedTimestamp = timestamp ? Date.parse(timestamp) : NaN;
        const known = Number.isFinite(parsedTimestamp);
        const inactive = known && now - parsedTimestamp > 24 * 60 * 60 * 1000;
        const chip = document.createElement('li');
        chip.className = `capture-status__chip${!known ? ' is-unknown' : inactive ? ' is-inactive' : ''}`;
        chip.innerHTML = toolDotHtml(provider);
        const text = document.createElement('span');
        const age = relativeTime(timestamp, now);
        text.textContent = !known
          ? `${toolLabel(provider)}: capture status unknown`
          : inactive
            ? `${toolLabel(provider)}: last recorded ${age}`
            : `${toolLabel(provider)} ${age}`;
        chip.appendChild(text);
        chip.title = known ? timestamp : 'Capture time unavailable';
        elements.captureStatus.appendChild(chip);
      });
      elements.captureStatus.hidden = !elements.captureStatus.children.length;
    }
    const banner = elements.storeHealthBanner;
    if (!banner) return;
    const unavailable = Boolean(store && (!store.database_exists || !store.readable));
    banner.hidden = !unavailable;
    banner.textContent = !unavailable ? '' : !store.database_exists
      ? `No usage database at ${store.path}. Install the capture hooks (see Setup in the README), then refresh.`
      : `Couldn't read the usage database at ${store.path}: ${store.error}. Run python scripts/doctor.py, then refresh.`;
  }

  function projectionSubtext(basis) {
    const text = typeof basis === 'string' ? basis.trim() : '';
    if (text && /\s/.test(text)) return text;
    return PROJECTION_PHRASES[text] || PROJECTION_DEFAULT;
  }

  function setReadoutRow(valueEl, subEl, value, sub, isEmpty) {
    if (valueEl) valueEl.textContent = value;
    if (subEl) subEl.textContent = sub;
    const row = valueEl && valueEl.closest('.readout__row');
    if (row) row.classList.toggle('is-empty', Boolean(isEmpty));
  }

  const SPLIT_COMPONENTS = [
    { key: 'read', label: 'Cache reads', tokenField: 'cached_input', costField: 'cache_read' },
    { key: 'write', label: 'Cache writes', tokenField: 'cache_write', costField: 'cache_write' },
    { key: 'input', label: 'Input', tokenField: 'uncached_input', costField: 'input' },
    { key: 'output', label: 'Output', tokenField: 'output', costField: 'output' },
  ];

  function finiteNumber(value) {
    if (value === null || value === undefined || value === '') return null;
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }

  function allocateDisplayCents(rawCosts, targetUsd) {
    const rawSum = rawCosts.reduce((sum, value) => sum + value, 0);
    const formattedTotal = Math.max(0, targetUsd).toLocaleString('en-US', {
      useGrouping: false,
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
    const targetCents = Math.round(Number(formattedTotal) * 100);
    if (targetCents <= 0 || rawSum <= 0) return rawCosts.map(() => 0);

    const parts = rawCosts.map((value, index) => {
      if (value <= 0) return { index, cents: 0, remainder: -1 };
      const exact = (value / rawSum) * targetCents;
      const cents = Math.floor(exact);
      return { index, cents, remainder: exact - cents };
    });
    let remaining = targetCents - parts.reduce((sum, part) => sum + part.cents, 0);
    if (remaining > 0) {
      const order = [...parts].sort((a, b) => b.remainder - a.remainder || a.index - b.index);
      for (let i = 0; i < order.length && remaining > 0; i += 1) {
        if (order[i].remainder < 0) continue;
        order[i].cents += 1;
        remaining -= 1;
      }
    } else if (remaining < 0) {
      const order = [...parts].sort((a, b) => a.remainder - b.remainder || b.index - a.index);
      for (let i = 0; i < order.length && remaining < 0; i += 1) {
        if (order[i].cents <= 0) continue;
        order[i].cents -= 1;
        remaining += 1;
      }
    }
    return parts.map((part) => part.cents);
  }

  function buildSplitTrack(trackModifier, items, total, valueKey, segPrefix, formatTitleValue) {
    const track = document.createElement('div');
    track.className = `split__track split__track--${trackModifier}`;
    if (!(total > 0)) {
      track.classList.add('split__track--empty');
      return track;
    }
    items.forEach((item) => {
      const raw = item[valueKey];
      if (!(raw > 0)) return;
      const seg = document.createElement('span');
      seg.className = `split__seg split__seg--${segPrefix}-${item.key}`;
      const percent = (raw / total) * 100;
      seg.style.flexGrow = String(percent);
      seg.title = `${item.label}: ${formatTitleValue(item)} (${percent.toFixed(1)}%)`;
      track.appendChild(seg);
    });
    if (!track.children.length) track.classList.add('split__track--empty');
    return track;
  }

  function updateMeterSplit(totals, { storeUnavailable, unpricedCount, totalCost }) {
    const container = elements.meterSplit;
    if (!container) return { hasUnattributedCost: false };

    const hideSplit = () => {
      container.hidden = true;
      container.replaceChildren();
      return { hasUnattributedCost: false };
    };

    if (storeUnavailable) return hideSplit();

    const hasTokenFields = SPLIT_COMPONENTS.some(({ tokenField }) => finiteNumber(totals[tokenField]) !== null);
    if (!hasTokenFields) return hideSplit();

    const { formatUsd, formatCompactSig } = window.DashboardUtils;
    const items = SPLIT_COMPONENTS.map((comp) => ({
      ...comp,
      tokens: Math.max(0, finiteNumber(totals[comp.tokenField]) ?? 0),
      cost: 0,
      costText: EMPTY_VALUE,
    }));
    const tokenTotal = items.reduce((sum, item) => sum + item.tokens, 0);
    if (!(tokenTotal > 0)) return hideSplit();

    const costSplitRaw = totals.cost_split_usd;
    const hasCostSplit = Boolean(
      costSplitRaw
      && typeof costSplitRaw === 'object'
      && !Array.isArray(costSplitRaw)
      && SPLIT_COMPONENTS.some(({ costField }) => finiteNumber(costSplitRaw[costField]) !== null),
    );

    let attributableCostSum = 0;
    if (hasCostSplit) {
      items.forEach((item) => {
        item.cost = Math.max(0, finiteNumber(costSplitRaw[item.costField]) ?? 0);
      });
      attributableCostSum = items.reduce((sum, item) => sum + item.cost, 0);
    }

    const reportedCostField = totals.cost_cached_usd !== undefined ? totals.cost_cached_usd : totals.total_cost_usd;
    const hasReportedTotal = finiteNumber(reportedCostField) !== null;
    const reportedCost = finiteNumber(reportedCostField) ?? totalCost;
    const hasUnattributedCost = hasCostSplit && reportedCost > 0 && (reportedCost - attributableCostSum) > 1e-6;
    const adjustment = hasCostSplit && hasReportedTotal && (reportedCost - attributableCostSum) < -1e-6
      ? reportedCost - attributableCostSum : 0;
    const isUnpriced = unpricedCount > 0 || totals.cost_complete === false;

    if (hasCostSplit && attributableCostSum > 0) {
      const targetUsd = !hasUnattributedCost && !adjustment && hasReportedTotal ? reportedCost : attributableCostSum;
      const cents = allocateDisplayCents(items.map((item) => item.cost), targetUsd);
      items.forEach((item, index) => {
        item.costText = formatUsd(cents[index] / 100, 2);
      });
    } else if (hasCostSplit && !isUnpriced && !hasUnattributedCost) {
      const zeroUsd = formatUsd(0, 2);
      items.forEach((item) => {
        item.costText = zeroUsd;
      });
    }

    const bars = document.createElement('div');
    bars.className = 'split__bars';
    bars.setAttribute('aria-hidden', 'true');

    const tokLabel = document.createElement('span');
    tokLabel.className = 'split__label';
    tokLabel.textContent = 'Tokens';
    const tokTrack = buildSplitTrack(
      'tokens',
      items,
      tokenTotal,
      'tokens',
      'tok',
      (item) => `${formatCompactSig(item.tokens)} tokens`,
    );

    const costLabel = document.createElement('span');
    costLabel.className = 'split__label';
    costLabel.textContent = 'Cost';
    const costTrack = buildSplitTrack(
      'cost',
      items,
      hasCostSplit ? attributableCostSum : 0,
      'cost',
      'usd',
      (item) => item.costText,
    );

    bars.append(tokLabel, tokTrack, costLabel, costTrack);

    const key = document.createElement('ul');
    key.className = 'split-key';
    key.setAttribute('aria-label', 'Token and cost split');

    items.forEach((item) => {
      const li = document.createElement('li');
      li.className = 'split-key__item';

      const head = document.createElement('div');
      head.className = 'split-key__head';

      const swatches = document.createElement('span');
      swatches.className = 'split-key__swatches';
      swatches.setAttribute('aria-hidden', 'true');

      const tokSwatch = document.createElement('span');
      tokSwatch.className = `split-key__swatch split-key__swatch--tok-${item.key}`;
      const usdSwatch = document.createElement('span');
      usdSwatch.className = `split-key__swatch split-key__swatch--usd-${item.key}`;
      swatches.append(tokSwatch, usdSwatch);

      const name = document.createElement('span');
      name.className = 'split-key__name';
      name.textContent = item.label;
      head.append(swatches, name);

      const tokensEl = document.createElement('div');
      tokensEl.className = 'split-key__tokens';
      tokensEl.textContent = formatCompactSig(item.tokens);
      const unit = document.createElement('span');
      unit.className = 'visually-hidden';
      unit.textContent = ' tokens';
      tokensEl.appendChild(unit);

      const costEl = document.createElement('div');
      costEl.className = 'split-key__cost';
      costEl.textContent = item.costText;

      li.append(head, tokensEl, costEl);
      key.appendChild(li);
    });

    container.replaceChildren(bars, key);
    container.hidden = false;
    return { hasUnattributedCost, adjustment };
  }

  /**
   * Update the drum register and the four readout rows. Only the register rolls;
   * the readout values are plain text.
   */
  function updateMeter(summary, analytics, request, { boot = false, immediate = false, previousSummary } = {}) {
    const totals = summary && typeof summary === 'object' ? summary : {};
    const details = analytics && typeof analytics === 'object' ? analytics : {};
    const { formatUsd, formatRate, formatInt, formatCompactSig } = window.DashboardUtils;
    const num = (value) => {
      const parsed = Number(value);
      return Number.isFinite(parsed) ? parsed : 0;
    };

    const totalTokens = num(totals.total_tokens);
    const totalCost = num(totals.cost_cached_usd ?? totals.total_cost_usd);
    const uncachedCost = num(totals.cost_uncached_usd);
    const savings = num(totals.savings_usd);
    const cacheHitRate = num(totals.cache_hit_rate);
    const sessionCount = num(totals.session_count);
    const callCount = num(totals.call_count);
    const unpricedCount = num(totals.unpriced_model_count);
    const burn = projectionAmount(details, request);
    const hasUsage = totalTokens > 0 || callCount > 0;
    const storeUnavailable = elements.storeHealthBanner && !elements.storeHealthBanner.hidden;
    const emptyText = storeUnavailable ? '' : NO_USAGE;

    if (elements.unpricedSummaryBanner) {
      const hasUnpriced = unpricedCount > 0;
      const banner = elements.unpricedSummaryBanner;
      banner.hidden = !hasUnpriced;
      banner.textContent = '';
      if (hasUnpriced) {
        const chip = document.createElement('span');
        chip.className = 'chip';
        chip.textContent = 'Unpriced';
        const text = document.createElement('span');
        text.textContent = `${formatInt(unpricedCount)} model${unpricedCount === 1 ? ' lacks' : 's lack'} a usable catalog rate. Spend totals are partial. See the Models tab for details.`;
        banner.append(chip, text);
      }
    }

    if (elements.meterLabel) {
      elements.meterLabel.textContent = `API value, ${describeRange(request.timeRange, request.start, request.end)}`;
    }
    const previousCost = previousSummary
      ? num(previousSummary.cost_cached_usd ?? previousSummary.total_cost_usd)
      : null;
    if (odometers.totalCost && previousCost !== totalCost) {
      if (immediate || initialMeterLoading) {
        odometers.totalCost.update(totalCost, true);
        initialMeterLoading = false;
      } else if (boot) {
        if (typeof odometers.totalCost.boot === 'function') odometers.totalCost.boot(totalCost);
        else odometers.totalCost.update(totalCost);
      } else {
        odometers.totalCost.update(totalCost);
      }
    }

    const splitState = updateMeterSplit(totals, { storeUnavailable, unpricedCount, totalCost });

    if (elements.cardSpendSubtext) {
      const lines = ['What this usage would cost at pay-as-you-go API rates.'];
      if (!hasUsage && !storeUnavailable) {
        lines.push(`${NO_USAGE}.`);
      } else if (savings > 0.005 && uncachedCost > 0) {
        lines.push(`Without caching ${formatUsd(uncachedCost)}. Caching saved ${formatUsd(savings)}.`);
      } else if (uncachedCost > 0) {
        lines.push(`Without caching ${formatUsd(uncachedCost)}.`);
      }
      if (unpricedCount > 0) lines.push('Some models have no catalog rate, so this total is partial.');
      if (splitState.hasUnattributedCost) lines.push('Some costs can’t be attributed to token types.');
      if (splitState.adjustment) lines.push(`A provider adjustment of ${formatUsd(splitState.adjustment)} can’t be attributed to token types.`);
      elements.cardSpendSubtext.textContent = '';
      lines.forEach((line) => {
        const p = document.createElement('p');
        p.textContent = line;
        elements.cardSpendSubtext.appendChild(p);
      });
    }

    const burnSub = projectionSubtext(details.projection_basis);
    setReadoutRow(
      elements.readoutBurn,
      elements.cardBurnSubtext,
      formatUsd(burn, 2),
      unpricedCount > 0 ? `${burnSub}, partial cost` : burnSub,
      false,
    );

    setReadoutRow(
      elements.readoutTokens,
      elements.cardTokensSubtext,
      formatCompactSig(totalTokens),
      totalTokens > 0 ? `${cacheHitRate.toFixed(1)}% read from cache` : emptyText,
      false,
    );

    if (totalTokens > 0) {
      setReadoutRow(
        elements.readoutRate,
        elements.cardRateSubtext,
        formatRate((totalCost / totalTokens) * 1e6),
        `${formatRate((uncachedCost / totalTokens) * 1e6)} per 1M without caching`,
        false,
      );
    } else {
      setReadoutRow(elements.readoutRate, elements.cardRateSubtext, EMPTY_VALUE, emptyText, true);
    }

    setReadoutRow(
      elements.readoutCalls,
      elements.cardCallsSubtext,
      formatInt(callCount),
      `${formatInt(sessionCount)} session${sessionCount === 1 ? '' : 's'}`,
      false,
    );
  }

  /**
   * Setup recurring auto-refresh timer
   */
  function scheduleAutoRefresh(delay) {
    if (state.refreshTimer) {
      clearTimeout(state.refreshTimer);
      state.refreshTimer = null;
    }

    if (!PageActivity.isActive() || !elements.autoRefreshToggle?.checked) return;
    state.refreshTimer = setTimeout(runAutoRefresh, Math.max(0, delay));
  }

  async function runAutoRefresh() {
    state.refreshTimer = null;
    if (!PageActivity.isActive() || !elements.autoRefreshToggle?.checked) return;
    if (state.activeUsageRequest !== null || state.autoRefreshInFlight) {
      scheduleAutoRefresh(1000);
      return;
    }

    state.autoRefreshInFlight = true;
    try {
      await fetchUsageData(false, false, true);
    } catch (err) {
      console.error('Error in auto-refresh fetchUsageData:', err);
    } finally {
      state.autoRefreshInFlight = false;
      scheduleAutoRefresh(state.autoRefreshInterval);
    }
  }

  function setupAutoRefresh() {
    if (!PageActivity.isActive()) {
      if (state.refreshTimer) clearTimeout(state.refreshTimer);
      state.refreshTimer = null;
      return;
    }
    if (!elements.autoRefreshToggle?.checked) {
      if (state.refreshTimer) clearTimeout(state.refreshTimer);
      state.refreshTimer = null;
      return;
    }
    const elapsed = state.lastFetchAt === null ? state.autoRefreshInterval : Date.now() - state.lastFetchAt;
    scheduleAutoRefresh(state.autoRefreshInterval - elapsed);
  }

  function handleActivityChange(isActive) {
    if (state.refreshTimer) clearTimeout(state.refreshTimer);
    state.refreshTimer = null;
    if (!isActive) {
      pauseSessionsWork();
      return;
    }

    const refreshEnabled = Boolean(elements.autoRefreshToggle?.checked);
    const elapsed = state.lastFetchAt === null ? Infinity : Date.now() - state.lastFetchAt;
    if (refreshEnabled && elapsed >= state.autoRefreshInterval) {
      state.pendingRender = null;
      runAutoRefresh();
      return;
    }

    if (state.pendingRender) {
      const pending = state.pendingRender;
      state.pendingRender = null;
      try {
        renderUsagePayload(
          pending.data,
          pending.request,
          pending.hasUsagePricing,
          pending.isUserInitiated,
          pending.etag || null,
          Boolean(pending.stagingSupported),
        );
        // Use the generation that produced this payload so a newer request discards stale follow-ups.
        loadDeferredSections(
          pending.data,
          pending.generation ?? state.usageRequestGeneration,
          pending.request,
        ).catch((err) => console.error('Error fetching deferred usage sections:', err));
      } catch (err) {
        console.error('Error rendering deferred usage payload:', err);
      }
    }
    // A completed poll refetches the open Sessions tab itself; otherwise refetch once now.
    refreshSessionsAfterUsage();
    setupAutoRefresh();
  }

  /* ----------------------------------------------------------- sessions tab */

  const SESSIONS_PAGE_SIZE = 100;
  const SESSIONS_SEARCH_DELAY_MS = 200;
  const SESSIONS_REFRESH_ERROR = "Couldn't refresh sessions. Showing the last page that loaded.";
  const SESSIONS_UNAVAILABLE = "Sessions aren't available until usage data loads. Check that the server is running, then refresh.";
  const SESSIONS_LOAD_ERROR = "Couldn't load sessions. Check that the server is running, then try again.";

  // The Sessions tab owns its request: one in-flight fetch, superseded by a generation counter.
  const sessionsView = {
    open: false,
    offset: 0,
    total: 0,
    shown: 0,
    query: '',
    scopeKey: null,
    hasPage: false,
    shownScope: null,
    shownOffset: 0,
    generation: 0,
    controller: null,
    timer: null,
  };

  /** Until the Sessions tab loads a page, the badge shows the summary's session count. */
  function updateSessionsBadgeFromSummary(summary) {
    const badge = elements.sessionsCountBadge;
    if (!badge || sessionsView.hasPage) return;
    const count = Number(summary.session_count);
    if (!Number.isFinite(count)) return;
    badge.textContent = `${window.DashboardUtils.formatInt(count)} ${count === 1 ? 'session' : 'sessions'}`;
  }

  function sessionsScopeKey(request) {
    return JSON.stringify([request.tool, request.timeRange, request.start, request.end]);
  }

  /** New dashboard filters invalidate the shown page and restart from the first one. */
  function resetSessionsScopeIfChanged(request) {
    const scopeKey = sessionsScopeKey(request);
    if (sessionsView.scopeKey === scopeKey) return false;
    sessionsView.scopeKey = scopeKey;
    resetSessionsPage();
    return true;
  }

  function resetSessionsPage() {
    sessionsView.offset = 0;
    sessionsView.total = 0;
    sessionsView.shown = 0;
    sessionsView.hasPage = false;
    sessionsView.shownScope = null;
    sessionsView.shownOffset = 0;
    showSessionsNote(false);
  }

  function sessionsCanFetch() {
    return sessionsView.open && sessionsView.timer === null
      && PageActivity.isActive() && state.appliedRequest !== null;
  }

  function setSessionsBusy(busy) {
    const tbody = elements.sessionsTableBody;
    if (!tbody || typeof tbody.setAttribute !== 'function') return;
    if (busy) tbody.setAttribute('aria-busy', 'true');
    else tbody.removeAttribute('aria-busy');
  }

  /** Non-blocking note for a failed refresh: the last valid page stays on screen. */
  function showSessionsNote(visible) {
    const note = elements.sessionsNote;
    if (!note) return;
    note.hidden = !visible;
    note.textContent = visible ? SESSIONS_REFRESH_ERROR : '';
  }

  function showSessionsMessage(text) {
    if (elements.sessionsTableBody) {
      elements.sessionsTableBody.innerHTML = `<tr><td colspan="7" class="empty-state">${text}</td></tr>`;
    }
  }

  function updateSessionsPager(loading = false) {
    const view = sessionsView;
    const { sessionsPager, sessionsRange, sessionsPrev, sessionsNext } = elements;
    if (sessionsPager) sessionsPager.hidden = !view.hasPage || view.total === 0;
    if (sessionsRange) {
      const fmt = window.DashboardUtils.formatInt;
      const first = view.shown > 0 ? view.offset + 1 : 0;
      sessionsRange.textContent = `${fmt(first)}–${fmt(view.offset + view.shown)} of ${fmt(view.total)}`;
    }
    if (sessionsPrev) sessionsPrev.disabled = loading || view.offset <= 0;
    if (sessionsNext) sessionsNext.disabled = loading || view.offset + SESSIONS_PAGE_SIZE >= view.total;
  }

  /** Abort the in-flight request and invalidate its result. */
  function cancelSessionsRequest() {
    if (sessionsView.controller) {
      sessionsView.controller.abort();
      sessionsView.controller = null;
    }
    sessionsView.generation += 1;
    setSessionsBusy(false);
  }

  /** Stop all Sessions work: timers and requests. Used when the tab closes or the page hides. */
  function pauseSessionsWork() {
    if (sessionsView.timer !== null) clearTimeout(sessionsView.timer);
    sessionsView.timer = null;
    cancelSessionsRequest();
    updateSessionsPager(false);
  }

  /**
   * Fetch the current Sessions page for the applied dashboard query. Only runs while
   * the tab is open and the page is active.
   * @param {boolean} [navigating=false] a page change: lock the pager until it lands
   */
  async function fetchSessions(navigating = false) {
    if (!sessionsCanFetch()) return;
    const view = sessionsView;
    const request = state.appliedRequest;
    const scopeKey = sessionsScopeKey(request);
    resetSessionsScopeIfChanged(request);
    if (!view.hasPage) {
      showSessionsMessage('Loading sessions');
      updateSessionsPager(true);
    } else if (navigating) {
      updateSessionsPager(true);
    }

    if (view.controller) view.controller.abort();
    const controller = new AbortController();
    view.controller = controller;
    const generation = ++view.generation;
    const params = {
      tool: request.tool,
      timeRange: request.timeRange,
      start: request.start,
      end: request.end,
      q: view.query,
      offset: view.offset,
      limit: SESSIONS_PAGE_SIZE,
    };
    const commitKey = JSON.stringify([scopeKey, params.q, params.offset]);
    // Everything that identifies a result set except its offset.
    const failedScope = JSON.stringify([scopeKey, params.q]);
    setSessionsBusy(true);

    let page;
    try {
      page = await window.DashboardApi.requestSessions(params, { signal: controller.signal });
    } catch (err) {
      if (generation !== view.generation) return;
      if (err && err.name === 'AbortError') return;
      view.controller = null;
      setSessionsBusy(false);
      console.warn('Failed to fetch sessions:', err);
      if (view.hasPage && view.shownScope === failedScope) {
        // A refresh or Prev/Next failed for the page's own filters and search, whatever its
        // offset: keep the valid page, restore its offset and say so inline.
        view.offset = view.shownOffset;
        showSessionsNote(true);
        updateSessionsPager(false);
        return;
      }
      view.hasPage = false;
      view.shownScope = null;
      view.total = 0;
      view.shown = 0;
      showSessionsNote(false);
      showSessionsMessage(SESSIONS_LOAD_ERROR);
      updateSessionsPager(false);
      return;
    }

    // A newer request, a closed tab or changed filters/search make this page stale.
    if (generation !== view.generation || !sessionsCanFetch()) return;
    const currentKey = JSON.stringify([sessionsScopeKey(state.appliedRequest), view.query, view.offset]);
    if (currentKey !== commitKey) return;
    view.controller = null;
    setSessionsBusy(false);

    const lastOffset = Math.floor(Math.max(page.total - 1, 0) / SESSIONS_PAGE_SIZE) * SESSIONS_PAGE_SIZE;
    if (page.sessions.length === 0 && page.total > 0 && lastOffset < view.offset) {
      // Rows were removed beneath the current page: step back to the last page that exists.
      view.offset = lastOffset;
      await fetchSessions(navigating);
      return;
    }

    view.total = page.total;
    view.offset = page.offset;
    view.shown = page.sessions.length;
    view.hasPage = true;
    view.shownOffset = view.offset;
    view.shownScope = failedScope;
    showSessionsNote(false);
    window.DashboardTables.renderSessionsTable(page, {
      tbody: elements.sessionsTableBody,
      countBadge: elements.sessionsCountBadge,
      searchQuery: view.query,
    });
    updateSessionsPager(false);
    if (navigating) {
      const scroller = elements.sessionsTableBody && elements.sessionsTableBody.closest
        && elements.sessionsTableBody.closest('.table-scroll');
      if (scroller) scroller.scrollTop = 0;
    }
  }

  /** Refetch the open Sessions tab after the dashboard summary settled (rendered). */
  function refreshSessionsAfterUsage() {
    if (!sessionsCanFetch()) return;
    fetchSessions().catch((err) => console.error('Error refreshing sessions:', err));
  }

  function setSessionsOpen(open) {
    if (sessionsView.open === open) return;
    sessionsView.open = open;
    if (!open) {
      pauseSessionsWork();
      return;
    }
    if (state.appliedRequest === null) {
      // Usage hasn't loaded (yet): say so; the next settled usage fetch loads the page.
      showSessionsMessage(SESSIONS_UNAVAILABLE);
      return;
    }
    fetchSessions().catch((err) => console.error('Error fetching sessions:', err));
  }

  function onSessionsSearchInput(value) {
    const query = value.trim();
    if (query === sessionsView.query) return;
    // Invalidate immediately. Only the network request is debounced.
    sessionsView.query = query;
    cancelSessionsRequest();
    resetSessionsPage();
    if (elements.sessionsCountBadge) elements.sessionsCountBadge.textContent = '';
    showSessionsMessage('Loading sessions');
    updateSessionsPager(true);
    if (sessionsView.timer !== null) clearTimeout(sessionsView.timer);
    sessionsView.timer = setTimeout(() => {
      sessionsView.timer = null;
      fetchSessions().catch((err) => console.error('Error searching sessions:', err));
    }, SESSIONS_SEARCH_DELAY_MS);
  }

  function goToSessionsPage(direction) {
    const view = sessionsView;
    const offset = view.offset + direction * SESSIONS_PAGE_SIZE;
    if (offset < 0 || offset >= view.total) return;
    view.offset = offset;
    fetchSessions(true).catch((err) => console.error('Error changing sessions page:', err));
  }

  /* ------------------------------------------------ custom range popover */

  function isRangePopoverOpen() {
    return Boolean(elements.rangePopover && !elements.rangePopover.hidden);
  }

  function openRangePopover() {
    if (!elements.rangePopover) return;
    if (!isRangePopoverOpen()) state.customDraftTool = state.requested.tool;
    elements.rangePopover.hidden = false;
    updateCustomEndHint();
    if (elements.customStartDate) elements.customStartDate.focus();
  }

  function closeRangePopover(restoreFocus) {
    if (!isRangePopoverOpen()) return;
    elements.rangePopover.hidden = true;
    state.customDraftTool = null;
    if (restoreFocus && elements.timeRangeSelect) elements.timeRangeSelect.focus();
  }

  /**
   * Close an unapplied custom draft and put the selector back on the range the
   * dashboard is actually showing.
   */
  function dismissRangePopover(restoreFocus) {
    if (!isRangePopoverOpen()) return;
    const toolChanged = state.customPending && state.requested.tool !== state.customDraftTool;
    if (state.customPending) {
      setCustomPending(false);
      if (elements.timeRangeSelect) elements.timeRangeSelect.value = state.requested.timeRange;
    }
    closeRangePopover(restoreFocus);
    if (toolChanged) {
      fetchUsageData(true).catch((err) => console.error('Error fetching usage data after dismissing a custom draft:', err));
    }
  }

  function syncCustomRangeEdit() {
    if (elements.customRangeEdit) elements.customRangeEdit.hidden = state.requested.timeRange !== 'custom';
  }

  /** Mark the visible custom range as a draft, or clear the draft marker. */
  function setCustomPending(pending) {
    state.customPending = Boolean(pending);
  }

  /** Show that a blank custom end date means the range ends at the current time. */
  function updateCustomEndHint() {
    if (elements.customEndNowLabel && elements.customEndDate) {
      elements.customEndNowLabel.hidden = Boolean(elements.customEndDate.value);
    }
  }

  /* ---------------------------------------------------------- tool filter */

  function syncToolFilter() {
    for (const radio of elements.toolRadios) {
      const selected = radio.getAttribute('data-tool') === state.requested.tool;
      radio.setAttribute('aria-checked', String(selected));
      radio.tabIndex = selected ? 0 : -1;
    }
  }

  function restoreAppliedFilters() {
    const applied = state.appliedRequest;
    if (!applied || activeFilterMatches(applied)) return;
    state.requested = applied;
    syncToolFilter();
    syncCustomRangeEdit();
    // A user may have opened a new draft while the failed request was pending.
    if (state.customPending) {
      state.customDraftTool = applied.tool;
      return;
    }
    if (elements.timeRangeSelect) elements.timeRangeSelect.value = applied.timeRange;
    if (elements.customStartDate) elements.customStartDate.value = applied.start;
    if (elements.customEndDate) elements.customEndDate.value = applied.end;
    updateCustomEndHint();
  }

  /** Tool radiogroup with roving tabindex and arrow key selection. */
  function setupToolFilter() {
    const radios = elements.toolRadios;
    const select = (radio, focus) => {
      if (focus) radio.focus();
      const tool = radio.getAttribute('data-tool') || 'all';
      if (tool === state.requested.tool) return;
      state.requested = { ...state.requested, tool };
      syncToolFilter();
      fetchUsageData(true).catch((err) => console.error('Error fetching usage data on tool change:', err));
    };

    radios.forEach((radio, index) => {
      radio.addEventListener('click', () => select(radio, false));
      radio.addEventListener('keydown', (event) => {
        let nextIndex = index;
        switch (event.key) {
          case 'ArrowRight':
          case 'ArrowDown':
            nextIndex = (index + 1) % radios.length;
            break;
          case 'ArrowLeft':
          case 'ArrowUp':
            nextIndex = (index - 1 + radios.length) % radios.length;
            break;
          case 'Home':
            nextIndex = 0;
            break;
          case 'End':
            nextIndex = radios.length - 1;
            break;
          default:
            return;
        }
        event.preventDefault();
        select(radios[nextIndex], true);
      });
    });
  }

  /**
   * Attach all DOM event listeners
   */
  function setupEventListeners() {
    PageActivity.onChange(handleActivityChange);
    setupToolFilter();

    // Time range dropdown switch
    if (elements.timeRangeSelect) {
      elements.timeRangeSelect.addEventListener('change', (e) => {
        const timeRange = e.target.value;
        const isCustom = timeRange === 'custom';
        setCustomPending(isCustom);
        if (isCustom) {
          // Wait for explicit Apply; keep last custom dates in the inputs.
          openRangePopover();
          return;
        }
        state.requested = { ...state.requested, timeRange };
        syncCustomRangeEdit();
        closeRangePopover(false);
        fetchUsageData(true).catch((err) => console.error('Error fetching usage data on time range select:', err));
      });
    }

    if (elements.customRangeEdit) {
      elements.customRangeEdit.addEventListener('click', () => {
        if (state.requested.timeRange !== 'custom') return;
        if (elements.timeRangeSelect) elements.timeRangeSelect.value = 'custom';
        if (elements.customStartDate) elements.customStartDate.value = state.requested.start;
        if (elements.customEndDate) elements.customEndDate.value = state.requested.end;
        setCustomPending(true);
        openRangePopover();
      });
    }

    // Custom date-range apply
    if (elements.customStartDate) {
      elements.customStartDate.addEventListener('change', () => {
        // A new start date begins a fresh draft range ending at now.
        setCustomPending(true);
        if (elements.customEndDate) elements.customEndDate.value = '';
        updateCustomEndHint();
      });
    }

    if (elements.customEndDate) {
      elements.customEndDate.addEventListener('change', () => {
        setCustomPending(true);
        updateCustomEndHint();
      });
    }

    if (elements.customRangeApply) {
      elements.customRangeApply.addEventListener('click', () => {
        const start = elements.customStartDate ? elements.customStartDate.value : '';
        const end = elements.customEndDate ? elements.customEndDate.value : '';
        if (!start) {
          window.DashboardUtils.showToast('Select a start date.', 'error');
          return;
        }
        if (end && start > end) {
          window.DashboardUtils.showToast('Start date must be on or before the end date.', 'error');
          return;
        }
        state.requested = { ...state.requested, timeRange: 'custom', start, end };
        setCustomPending(false);
        syncCustomRangeEdit();
        if (elements.timeRangeSelect) elements.timeRangeSelect.value = 'custom';
        closeRangePopover(true);
        fetchUsageData(true).catch((err) => console.error('Error fetching usage data on custom range apply:', err));
      });
    }

    // Dismiss the popover with Escape or a press outside of the range control.
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && isRangePopoverOpen()) {
        event.preventDefault();
        dismissRangePopover(true);
      }
    });
    document.addEventListener('pointerdown', (event) => {
      if (!isRangePopoverOpen()) return;
      if (elements.rangeControl && elements.rangeControl.contains(event.target)) return;
      dismissRangePopover(false);
    });

    // Auto-refresh toggle
    if (elements.autoRefreshToggle) {
      elements.autoRefreshToggle.addEventListener('change', () => {
        setupAutoRefresh();
      });
    }

    // Refresh interval dropdown
    if (elements.refreshInterval) {
      elements.refreshInterval.addEventListener('change', (e) => {
        state.autoRefreshInterval = parseInt(e.target.value, 10) || DEFAULT_REFRESH_INTERVAL_MS;
        setupAutoRefresh();
      });
    }

    // Refresh now button
    if (elements.refreshBtn) {
      elements.refreshBtn.addEventListener('click', () => {
        fetchUsageData(true).catch((err) => console.error('Error on manual refresh:', err));
      });
    }

    // Sessions search: debounced, answered by the server across every matching session
    if (elements.sessionsSearch) {
      elements.sessionsSearch.addEventListener('input', (e) => onSessionsSearchInput(e.target.value));
    }
    if (elements.sessionsPrev) {
      elements.sessionsPrev.addEventListener('click', () => goToSessionsPage(-1));
    }
    if (elements.sessionsNext) {
      elements.sessionsNext.addEventListener('click', () => goToSessionsPage(1));
    }

    setupDetailsTabs();
    setupTopbarScroll();
  }

  /**
   * Hairline under the sticky topbar once the page has scrolled.
   */
  function setupTopbarScroll() {
    const topbar = elements.topbar;
    if (!topbar) return;
    const update = () => topbar.classList.toggle('is-scrolled', window.scrollY > 4);
    window.addEventListener('scroll', update, { passive: true });
    update();
  }

  /**
   * Models / Sessions / Insights tablist with roving tabindex.
   */
  function setupDetailsTabs() {
    const tabs = Array.from(document.querySelectorAll('.details-tab'));
    if (tabs.length === 0) return;

    const selectTab = (tab) => {
      tabs.forEach((item) => {
        const selected = item === tab;
        item.setAttribute('aria-selected', selected ? 'true' : 'false');
        item.tabIndex = selected ? 0 : -1;
        const panelId = item.getAttribute('aria-controls');
        const panel = document.getElementById(panelId);
        if (panel) panel.hidden = !selected;
      });
      const selectedPanel = tab.getAttribute('aria-controls');
      setSessionsOpen(selectedPanel === 'panel-sessions');
      setInsightsOpen(selectedPanel === 'panel-insights');
      requestLandingDetails();
    };

    tabs.forEach((tab, index) => {
      tab.addEventListener('click', () => selectTab(tab));
      tab.addEventListener('keydown', (event) => {
        if (event.key !== 'ArrowRight' && event.key !== 'ArrowLeft' && event.key !== 'Home' && event.key !== 'End') {
          return;
        }
        event.preventDefault();
        let nextIndex = index;
        if (event.key === 'ArrowRight') nextIndex = (index + 1) % tabs.length;
        if (event.key === 'ArrowLeft') nextIndex = (index - 1 + tabs.length) % tabs.length;
        if (event.key === 'Home') nextIndex = 0;
        if (event.key === 'End') nextIndex = tabs.length - 1;
        const next = tabs[nextIndex];
        selectTab(next);
        next.focus();
      });
    });
  }

  /**
   * Cache DOM elements for fast access.
   * Renderers receive the elements they need as explicit arguments; charts
   * look up their own mount points.
   */
  function cacheElements() {
    elements.topbar = document.getElementById('topbar');
    const toolFilter = document.getElementById('tool-filter');
    elements.toolRadios = Array.from(toolFilter?.querySelectorAll('[role="radio"]') || []);
    elements.rangeControl = document.getElementById('range-control');
    elements.rangePopover = document.getElementById('range-popover');
    elements.timeRangeSelect = document.getElementById('time-range-select');
    elements.customRangeEdit = document.getElementById('custom-range-edit');
    elements.customStartDate = document.getElementById('custom-start-date');
    elements.customEndDate = document.getElementById('custom-end-date');
    elements.customEndNowLabel = document.getElementById('custom-end-now-label');
    elements.customRangeApply = document.getElementById('custom-range-apply');
    elements.autoRefreshToggle = document.getElementById('auto-refresh-toggle');
    elements.refreshInterval = document.getElementById('refresh-interval');
    elements.refreshBtn = document.getElementById('refresh-btn');
    elements.themeToggle = document.getElementById('theme-toggle');
    elements.lastSyncedBadge = document.getElementById('last-synced-badge');
    elements.captureStatus = document.getElementById('capture-status');
    elements.storeHealthBanner = document.getElementById('store-health-banner');

    elements.meterLabel = document.getElementById('meter-label');
    elements.meterSplit = document.getElementById('meter-split');
    elements.cardSpendSubtext = document.getElementById('card-spend-subtext');
    elements.readoutBurn = document.getElementById('readout-burn');
    elements.readoutTokens = document.getElementById('readout-tokens');
    elements.readoutRate = document.getElementById('readout-rate');
    elements.readoutCalls = document.getElementById('readout-calls');
    elements.cardBurnSubtext = document.getElementById('card-burn-subtext');
    elements.cardTokensSubtext = document.getElementById('card-tokens-subtext');
    elements.cardRateSubtext = document.getElementById('card-rate-subtext');
    elements.cardCallsSubtext = document.getElementById('card-calls-subtext');

    elements.analyticsWindowBadge = document.getElementById('analytics-window-badge');
    elements.analyticsCallCount = document.getElementById('analytics-call-count');
    elements.analyticsAvgCost = document.getElementById('analytics-avg-cost');
    elements.analyticsAvgTokens = document.getElementById('analytics-avg-tokens');
    elements.analyticsMonthlyProjection = document.getElementById('analytics-monthly-projection');
    elements.analyticsProjectionBasis = document.getElementById('analytics-projection-basis');
    elements.analyticsPeakDayCost = document.getElementById('analytics-peak-day-cost');
    elements.analyticsPeakDayDetail = document.getElementById('analytics-peak-day-detail');
    elements.analyticsActiveDays = document.getElementById('analytics-active-days');
    elements.topSessionsTableBody = document.getElementById('top-sessions-table-body');
    elements.comparisonSubtitle = document.getElementById('comparison-subtitle');
    elements.comparisonContent = document.getElementById('comparison-content');
    elements.driversSubtitle = document.getElementById('drivers-subtitle');
    elements.driversContent = document.getElementById('drivers-content');

    elements.unpricedBanner = document.getElementById('unpriced-banner');
    elements.unpricedSummaryBanner = document.getElementById('unpriced-summary-banner');

    elements.modelLedger = document.getElementById('model-ledger');
    elements.modelsCountBadge = document.getElementById('models-count-badge');
    elements.cardHaikuSubtext = document.getElementById('card-haiku-subtext');
    elements.pricingStatus = document.getElementById('pricing-status');
    elements.modelsTableBody = document.getElementById('models-table-body');

    elements.sessionsCountBadge = document.getElementById('sessions-count-badge');
    elements.sessionsSearch = document.getElementById('sessions-search');
    elements.sessionsTableBody = document.getElementById('sessions-table-body');
    elements.sessionsNote = document.getElementById('sessions-note');
    elements.sessionsPager = document.getElementById('sessions-pager');
    elements.sessionsRange = document.getElementById('sessions-range');
    elements.sessionsPrev = document.getElementById('sessions-prev');
    elements.sessionsNext = document.getElementById('sessions-next');
  }

  /**
   * Main Initialization Routine
   */
  async function init() {
    cacheElements();
    initOdometers();
    setupTheme();
    if (typeof odometers.totalCost?.startLoading === 'function') {
      odometers.totalCost.startLoading();
      initialMeterLoading = true;
    }
    setupEventListeners();

    // Usage includes the matching pricing catalog on current servers.
    try {
      await fetchUsageData(false, true);
    } catch (err) {
      console.error('Initial fetchUsageData error:', err);
    }

    // Start auto-refresh timer
    setupAutoRefresh();
  }

  // Execute on DOM ready
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => {
      init().catch((err) => console.error('Initialization error:', err));
    });
  } else {
    init().catch((err) => console.error('Initialization error:', err));
  }
})();
