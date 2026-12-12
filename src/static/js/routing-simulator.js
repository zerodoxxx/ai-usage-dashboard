/**
 * DashboardRoutingSimulator - Lazy-loaded, read-only model routing what-if simulator
 * inside the Insights tab. Uses /api/routing-simulation with the active dashboard
 * filter query and guards against stale responses and filter changes.
 *
 * Depends on: window.DashboardUtils (falls back cleanly in minimal test harnesses).
 */
(function () {
  'use strict';

  const PROVIDER_LABELS = {
    claude: 'Claude',
    codex: 'Codex',
    antigravity: 'Antigravity',
    agy: 'Antigravity',
    deepseek: 'DeepSeek',
  };

  const ROLE_LABELS = {
    all: 'All roles',
    driver: 'Driver',
    subagent: 'Subagent',
  };

  const REASON_MESSAGES = {
    no_usage_data: 'No usage data is available in the current filter.',
    missing_source_model: 'Select a source model to simulate.',
    ambiguous_source_model: 'Source model matches multiple providers; choose a provider-qualified model.',
    missing_destination_model: 'Select a destination model to simulate.',
    unknown_destination_model: 'Destination model is not in the pricing catalog.',
    unpriced_destination_model: 'Destination model has no usable catalog rates.',
    ambiguous_destination_model: 'Destination model matches multiple providers; choose a provider-qualified model.',
    missing_lineage: 'Driver and subagent lineage is unavailable for this dataset. Try All roles.',
    stripped_mixed_model_sessions: 'Role filtering is unavailable for stripped mixed-model sessions. Try All roles.',
    unknown_source_price: 'The selected source model has no catalog rate and no reported cost, so savings cannot be estimated for it.',
    invalid_role: 'Selected role must be All roles, Driver, or Subagent.',
    unknown_price: 'Some other usage lacks a catalog rate or reported cost and was excluded.',
    unknown_lineage: 'Some sessions have unknown driver/subagent lineage and were excluded.',
    no_matching_usage: 'No usage matched the selected source model and role.',
  };

  const EXCLUDED_REASON_LABELS = {
    unknown_price: 'missing catalog rate',
    unknown_source_price: 'missing source price',
    unknown_lineage: 'unknown session lineage',
    missing_lineage: 'missing session lineage',
    stripped_mixed_model_sessions: 'mixed-model session breakdown unavailable',
  };

  const state = {
    initialized: false,
    expanded: false,
    insightsOpen: false,
    scope: null,
    scopeKey: null,
    loadedScopeKey: null,
    options: null,
    optionsGeneration: 0,
    simGeneration: 0,
    optionsController: null,
    simController: null,
    loadingOptions: false,
    loadingSimulation: false,
  };

  const el = {};

  function utils() {
    return window.DashboardUtils || {};
  }

  function escapeHtml(value) {
    if (typeof utils().escapeHtml === 'function') {
      return utils().escapeHtml(String(value ?? ''));
    }
    return String(value ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#039;');
  }

  function formatUsd(amount, decimals = 2) {
    if (typeof utils().formatUsd === 'function') {
      return utils().formatUsd(amount, decimals);
    }
    const n = Number(amount);
    const safe = Number.isFinite(n) ? n : 0;
    return `${safe < 0 ? '-' : ''}$${Math.abs(safe).toFixed(decimals)}`;
  }

  function formatUsdSmart(amount) {
    const n = Number(amount);
    const safe = Number.isFinite(n) ? n : 0;
    const precision = (safe === 0 || Math.abs(safe) >= 0.01) ? 2 : 4;
    return formatUsd(safe, precision);
  }

  function formatSignedUsd(amount) {
    if (amount === null || amount === undefined || !Number.isFinite(Number(amount))) {
      return 'n/a';
    }
    const n = Number(amount);
    const precision = (n === 0 || Math.abs(n) >= 0.01) ? 2 : 4;
    const sign = n < 0 ? '−' : n > 0 ? '+' : '';
    return `${sign}${formatUsd(Math.abs(n), precision)}`;
  }

  function formatSignedPct(pct) {
    if (pct === null || pct === undefined || !Number.isFinite(Number(pct))) {
      return 'n/a';
    }
    const n = Number(pct);
    const sign = n < 0 ? '−' : n > 0 ? '+' : '';
    return `${sign}${Math.abs(n).toFixed(1)}%`;
  }

  function formatCompact(value) {
    if (typeof utils().formatCompactNumber === 'function') {
      return utils().formatCompactNumber(Number(value || 0));
    }
    return String(Number(value || 0));
  }

  function formatInt(value) {
    if (typeof utils().formatInt === 'function') {
      return utils().formatInt(value);
    }
    const n = Number(value);
    return (Number.isFinite(n) ? Math.round(n) : 0).toLocaleString('en-US');
  }

  function providerLabel(provider) {
    const key = String(provider || '').trim().toLowerCase();
    if (!key || key === 'unknown') return '';
    if (Object.hasOwn(PROVIDER_LABELS, key)) return PROVIDER_LABELS[key];
    return key.charAt(0).toUpperCase() + key.slice(1);
  }

  function normalizeScope(request) {
    if (!request || typeof request !== 'object') return null;
    const tool = String(request.tool || 'all');
    const timeRange = String(request.timeRange || request.time_range || 'month');
    const start = String(request.start || '');
    const end = String(request.end || '');
    return { tool, timeRange, start, end };
  }

  function scopeKeyFor(scope) {
    if (!scope) return null;
    return JSON.stringify([scope.tool, scope.timeRange, scope.start, scope.end]);
  }

  function buildSimulationUrl(scope, scenario = null) {
    const query = new URLSearchParams({
      tool: scope.tool || 'all',
      time_range: scope.timeRange || 'month',
    });
    if (scope.timeRange === 'custom') {
      if (scope.start) query.set('start', scope.start);
      if (scope.end) query.set('end', scope.end);
    }
    if (scenario) {
      query.set('source_model', scenario.sourceModel);
      query.set('destination_model', scenario.destinationModel);
      query.set('role', scenario.role || 'all');
    }
    return `/api/routing-simulation?${query.toString()}`;
  }

  function cacheElements() {
    el.toggle = document.getElementById('routing-sim-toggle');
    el.panel = document.getElementById('routing-sim-panel');
    el.form = document.getElementById('routing-sim-form');
    el.source = document.getElementById('routing-sim-source');
    el.role = document.getElementById('routing-sim-role');
    el.destination = document.getElementById('routing-sim-destination');
    el.calculate = document.getElementById('routing-sim-calculate');
    el.status = document.getElementById('routing-sim-status');
    el.error = document.getElementById('routing-sim-error');
    el.results = document.getElementById('routing-sim-results');
    el.panelInsights = document.getElementById('panel-insights');
  }

  function setStatus(message) {
    if (!el.status) return;
    if (message) {
      el.status.textContent = message;
      el.status.hidden = false;
    } else {
      el.status.textContent = '';
      el.status.hidden = true;
    }
  }

  function setError(message, { allowRetry = false } = {}) {
    if (!el.error) return;
    if (!message) {
      el.error.innerHTML = '';
      el.error.hidden = true;
      return;
    }
    const retryHtml = allowRetry
      ? ' <button type="button" class="control" data-action="retry-options" style="margin-left: auto;">Retry</button>'
      : '';
    el.error.innerHTML = `<span class="chip">Error</span><span>${escapeHtml(message)}</span>${retryHtml}`;
    el.error.hidden = false;
  }

  function clearResults() {
    if (!el.results) return;
    el.results.innerHTML = '';
    el.results.hidden = true;
  }

  function syncControlAvailability() {
    const busy = state.loadingOptions || state.loadingSimulation;
    if (el.panel && typeof el.panel.setAttribute === 'function') {
      if (busy) el.panel.setAttribute('aria-busy', 'true');
      else if (typeof el.panel.removeAttribute === 'function') el.panel.removeAttribute('aria-busy');
    }
    const sources = Array.isArray(state.options && state.options.source_models)
      ? state.options.source_models
      : [];
    const destinations = Array.isArray(state.options && state.options.destination_models)
      ? state.options.destination_models
      : [];
    const hasOptions = state.loadedScopeKey === state.scopeKey
      && sources.length > 0
      && destinations.length > 0;
    const disableInputs = state.loadingOptions || !hasOptions;
    if (el.source) el.source.disabled = disableInputs;
    if (el.role) el.role.disabled = disableInputs;
    if (el.destination) el.destination.disabled = disableInputs;
    if (el.calculate) el.calculate.disabled = busy || !hasOptions;
  }

  function setSelectOptions(selectEl, placeholderText, items) {
    if (!selectEl) return;
    const createOption = (value, label) => {
      const opt = document.createElement('option');
      opt.value = value;
      opt.textContent = label;
      return opt;
    };
    const nodes = [createOption('', placeholderText)];
    items.forEach(({ value, label }) => nodes.push(createOption(value, label)));
    if (typeof selectEl.replaceChildren === 'function') {
      selectEl.replaceChildren(...nodes);
    } else {
      selectEl.innerHTML = '';
      nodes.forEach((opt) => selectEl.appendChild(opt));
    }
    selectEl.value = '';
  }

  function sourceOptionValue(item) {
    const provider = String(item && item.provider || '').trim().toLowerCase();
    if (provider && provider !== 'unknown') {
      return String(item.key || item.canonical_model || '');
    }
    return String(item && (item.canonical_model || item.key) || '');
  }

  function sourceOptionLabel(item) {
    const name = String(item && (item.canonical_model || item.key) || 'unknown');
    const prov = providerLabel(item && item.provider);
    const meta = [];
    if (prov) meta.push(prov);
    meta.push(`${formatCompact(item && item.total_tokens)} tok`);
    if (item && item.priced === false) meta.push('unpriced');
    return `${name} (${meta.join(' · ')})`;
  }

  function destinationOptionLabel(item) {
    const name = String(item && (item.canonical_model || item.key) || 'unknown');
    const prov = providerLabel(item && item.provider);
    const meta = [];
    if (prov) meta.push(prov);
    if (item && item.has_off_peak) meta.push('off-peak');
    return meta.length ? `${name} (${meta.join(' · ')})` : name;
  }

  function resetSelects() {
    setSelectOptions(el.source, 'Select source model', []);
    setSelectOptions(el.destination, 'Select destination model', []);
    if (el.role) el.role.value = 'all';
  }

  function populateSelects(options) {
    const sources = Array.isArray(options && options.source_models) ? options.source_models : [];
    const destinations = Array.isArray(options && options.destination_models) ? options.destination_models : [];
    setSelectOptions(
      el.source,
      'Select source model',
      sources.map((item) => ({ value: sourceOptionValue(item), label: sourceOptionLabel(item) })),
    );
    setSelectOptions(
      el.destination,
      'Select destination model',
      destinations.map((item) => ({
        value: String(item && (item.key || item.canonical_model) || ''),
        label: destinationOptionLabel(item),
      })),
    );
    if (el.role) el.role.value = 'all';
  }

  function abortOptions() {
    state.optionsGeneration += 1;
    if (state.optionsController) {
      state.optionsController.abort();
      state.optionsController = null;
    }
    state.loadingOptions = false;
  }

  function abortSimulation() {
    state.simGeneration += 1;
    if (state.simController) {
      state.simController.abort();
      state.simController = null;
    }
    state.loadingSimulation = false;
  }

  function abortPending() {
    abortOptions();
    abortSimulation();
    syncControlAvailability();
  }

  async function readErrorDetail(res) {
    try {
      const text = await res.text();
      if (text) {
        try {
          const parsed = JSON.parse(text);
          if (parsed && typeof parsed.detail === 'string' && parsed.detail.trim()) {
            return parsed.detail.trim();
          }
        } catch {
          return text.trim();
        }
      }
    } catch {
      /* Ignore response body read errors. */
    }
    return `API error ${res.status}${res.statusText ? ` ${res.statusText}` : ''}`;
  }

  function canLoadOptions() {
    return Boolean(state.expanded && state.insightsOpen && state.scope && state.scopeKey);
  }

  async function loadOptions() {
    if (!canLoadOptions()) return;
    abortOptions();
    abortSimulation();

    const gen = state.optionsGeneration;
    const scope = state.scope;
    const scopeKey = state.scopeKey;
    const controller = typeof AbortController === 'function' ? new AbortController() : null;
    state.optionsController = controller;
    state.loadingOptions = true;
    clearResults();
    setError('');
    setStatus('Loading available models…');
    syncControlAvailability();

    try {
      const url = buildSimulationUrl(scope);
      const init = { cache: 'no-store' };
      if (controller) init.signal = controller.signal;
      const res = await fetch(url, init);
      if (gen !== state.optionsGeneration || scopeKey !== state.scopeKey || !canLoadOptions()) return;
      if (!res.ok) {
        throw new Error(await readErrorDetail(res));
      }
      const data = await res.json();
      if (gen !== state.optionsGeneration || scopeKey !== state.scopeKey || !canLoadOptions()) return;

      state.options = data && typeof data === 'object' ? data : {};
      state.loadedScopeKey = scopeKey;
      populateSelects(state.options);

      const sources = Array.isArray(state.options.source_models) ? state.options.source_models : [];
      const destinations = Array.isArray(state.options.destination_models) ? state.options.destination_models : [];
      if (sources.length === 0) {
        setStatus('No model usage recorded in this filter.');
      } else if (destinations.length === 0) {
        setStatus('Observed models in this filter have no catalog rates, so there are no priced destination models to route to.');
      } else {
        setStatus('');
      }
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      if (gen !== state.optionsGeneration || scopeKey !== state.scopeKey || !canLoadOptions()) return;
      state.options = null;
      state.loadedScopeKey = null;
      resetSelects();
      setStatus('');
      const detail = err && err.message ? err.message : 'Request failed';
      setError(`Couldn't load simulation models: ${detail}`, { allowRetry: true });
    } finally {
      if (state.optionsController === controller) {
        state.optionsController = null;
        state.loadingOptions = false;
      }
      syncControlAvailability();
    }
  }

  function formatReasons(reasons) {
    const list = Array.isArray(reasons) ? reasons.filter(Boolean) : [];
    if (!list.length) return 'Unable to run simulation with the selected inputs.';
    return list
      .map((reason) => REASON_MESSAGES[reason] || `${String(reason).replace(/_/g, ' ')}.`)
      .join(' ');
  }

  function buildExcludedHtml(result) {
    const excluded = result && result.excluded && typeof result.excluded === 'object' ? result.excluded : null;
    const excludedTokens = Number(excluded && excluded.total_tokens || 0);
    const excludedCalls = Number(excluded && excluded.call_count || 0);
    const excludedSessions = Number(excluded && excluded.session_count || 0);
    const hasExcluded = excludedTokens > 0 || excludedCalls > 0 || excludedSessions > 0;
    if (!hasExcluded && result && result.cost_complete !== false) return '';

    const byReason = excluded && excluded.by_reason && typeof excluded.by_reason === 'object'
      ? Object.entries(excluded.by_reason)
      : [];
    const reasonParts = byReason.map(([reason, bucket]) => {
      const label = EXCLUDED_REASON_LABELS[reason] || reason;
      const tokens = Number(bucket && bucket.total_tokens || 0);
      return `${label} (${formatCompact(tokens)} tokens)`;
    });
    const models = Array.isArray(excluded && excluded.models) ? excluded.models.filter(Boolean) : [];
    const parts = [];
    if (hasExcluded) {
      parts.push(
        `Excluded ${formatCompact(excludedTokens)} tokens across ${formatInt(excludedCalls)} calls`
        + ` (${formatInt(excludedSessions)} ${excludedSessions === 1 ? 'session' : 'sessions'})`,
      );
    } else {
      parts.push('Some usage lacked complete pricing or lineage details');
    }
    if (reasonParts.length) {
      parts.push(`Reasons: ${reasonParts.join('; ')}`);
    }
    if (models.length) {
      parts.push(`Models: ${models.join(', ')}`);
    }
    return `
      <div class="notice notice--inline" role="status" style="margin-top: 12px; margin-bottom: 0;">
        <span class="chip">Excluded</span>
        <span>${escapeHtml(parts.join('. '))}.</span>
      </div>
    `;
  }

  function modelDisplayLabel(descriptor, fallback) {
    if (descriptor && typeof descriptor === 'object') {
      return String(descriptor.canonical_model || descriptor.input_model || fallback || 'unknown');
    }
    return String(fallback || 'unknown');
  }

  function selectedUnpricedSource(result) {
    const requested = result && result.source && result.source.input_model;
    const value = String(requested || (el.source ? el.source.value : '') || '');
    const sources = Array.isArray(state.options && state.options.source_models)
      ? state.options.source_models
      : [];
    const match = sources.find((item) => sourceOptionValue(item) === value);
    return match && match.priced === false ? match : null;
  }

  function hasNoRoutedUsage(result) {
    const reasons = Array.isArray(result.reasons) ? result.reasons : [];
    return result.status === 'no_matching_usage' || reasons.includes('no_matching_usage');
  }

  function renderSimulationResult(result) {
    if (!el.results) return;
    if (!result || typeof result !== 'object') {
      clearResults();
      setError('Unexpected response from routing simulator.');
      return;
    }

    if (result.ok === false) {
      clearResults();
      setError(formatReasons(result.reasons));
      const excludedHtml = buildExcludedHtml(result);
      if (excludedHtml) {
        el.results.innerHTML = excludedHtml;
        el.results.hidden = false;
      }
      return;
    }

    setError('');
    const sourceLabel = modelDisplayLabel(result.source, el.source && el.source.value);
    const destLabel = modelDisplayLabel(result.destination, el.destination && el.destination.value);
    const roleKey = String(result.role || 'all');
    const roleLabel = ROLE_LABELS[roleKey] || roleKey;
    const routed = result.routed && typeof result.routed === 'object' ? result.routed : {};
    const untouched = result.untouched && typeof result.untouched === 'object' ? result.untouched : {};
    const excludedHtml = buildExcludedHtml(result);

    if (hasNoRoutedUsage(result)) {
      let message;
      const unpricedSource = selectedUnpricedSource(result);
      if (unpricedSource) {
        message = `${modelDisplayLabel(unpricedSource, sourceLabel)} has no catalog rate, and no usage with a reported cost matched, so savings cannot be estimated for it.`;
      } else {
        const untouchedKind = result.cost_complete === false ? 'Untouched priced spend' : 'Untouched view spend';
        const untouchedText = Number(result.baseline_cost_usd || 0) > 0
          ? ` ${untouchedKind} remains ${formatUsdSmart(result.baseline_cost_usd)}.`
          : '';
        message = `No matching usage for ${sourceLabel} (${roleLabel}) in the current filter.${untouchedText}`;
      }
      el.results.innerHTML = `
        <p class="comparison__empty" style="padding: 8px 0;">${escapeHtml(message)}</p>
        ${excludedHtml}
      `;
      el.results.hidden = false;
      return;
    }

    const baseline = Number(result.baseline_cost_usd || 0);
    const simulated = Number(result.simulated_cost_usd || 0);
    const savings = Number(result.savings_usd || 0);
    const costDelta = Number(result.cost_delta_usd ?? (simulated - baseline));
    const savingsPct = result.savings_pct;
    const isIncrease = savings < 0 || costDelta > 0;
    const isSavings = savings > 0;

    const savingsClass = isIncrease
      ? 'cell-negative'
      : isSavings
        ? 'comparison-positive'
        : 'comparison-neutral';
    const savingsHeading = isIncrease ? 'Cost increase' : 'Estimated savings';
    let savingsDetail;
    if (result.is_identity) {
      savingsDetail = 'Same model selected — spend unchanged';
    } else if (isIncrease) {
      savingsDetail = `Repricing increases total spend by ${formatSignedUsd(Math.abs(costDelta))}`;
    } else if (isSavings && routed.savings_pct !== null && routed.savings_pct !== undefined) {
      savingsDetail = `${formatSignedPct(routed.savings_pct)} on routed ${escapeHtml(sourceLabel)} usage`;
    } else if (savings === 0) {
      savingsDetail = 'Matching effective cost across routed tokens';
    } else {
      savingsDetail = `${escapeHtml(sourceLabel)} → ${escapeHtml(destLabel)}`;
    }

    const routedTokens = Number(routed.total_tokens || 0);
    const routedCalls = Number(routed.call_count || 0);
    const routedSessions = Number(routed.session_count || 0);
    const cacheRate = Number(routed.cache_hit_rate || 0);

    el.results.innerHTML = `
      <dl class="stat-grid" style="margin-bottom: 16px;">
        <div class="stat">
          <dt class="stat__label">Current cost</dt>
          <dd class="stat__value">${escapeHtml(formatUsdSmart(baseline))}</dd>
          <dd class="stat__detail">Routed ${escapeHtml(formatUsdSmart(routed.baseline_cost_usd || 0))} · Untouched ${escapeHtml(formatUsdSmart(untouched.cost_usd || 0))}</dd>
        </div>
        <div class="stat">
          <dt class="stat__label">Repriced cost</dt>
          <dd class="stat__value">${escapeHtml(formatUsdSmart(simulated))}</dd>
          <dd class="stat__detail">Routed ${escapeHtml(formatUsdSmart(routed.simulated_cost_usd || 0))} at ${escapeHtml(destLabel)} rates</dd>
        </div>
        <div class="stat">
          <dt class="stat__label">${escapeHtml(savingsHeading)}</dt>
          <dd class="stat__value ${savingsClass}">${escapeHtml(formatSignedUsd(savings))} <span class="comparison__pct">(${escapeHtml(formatSignedPct(savingsPct))})</span></dd>
          <dd class="stat__detail">${savingsDetail}</dd>
        </div>
      </dl>
      <div class="table-scroll" role="region" aria-label="Routed usage slice details" tabindex="0">
        <table class="data-table">
          <caption class="visually-hidden">Counterfactual comparison for ${escapeHtml(sourceLabel)} routed to ${escapeHtml(destLabel)}</caption>
          <thead>
            <tr>
              <th scope="col">Scope</th>
              <th scope="col" class="cell-right">Sessions / Calls</th>
              <th scope="col" class="cell-right">Tokens (Cache hit)</th>
              <th scope="col" class="cell-right">Current</th>
              <th scope="col" class="cell-right">Repriced</th>
              <th scope="col" class="cell-right">Savings</th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <th scope="row">Routed (${escapeHtml(roleLabel)})</th>
              <td class="cell-num">${escapeHtml(formatInt(routedSessions))} / ${escapeHtml(formatInt(routedCalls))}</td>
              <td class="cell-num">${escapeHtml(formatCompact(routedTokens))} (${escapeHtml(cacheRate.toFixed(1))}%)</td>
              <td class="cell-num">${escapeHtml(formatUsdSmart(routed.baseline_cost_usd || 0))}</td>
              <td class="cell-num">${escapeHtml(formatUsdSmart(routed.simulated_cost_usd || 0))}</td>
              <td class="cell-num ${savingsClass}"><span class="comparison__delta">${escapeHtml(formatSignedUsd(routed.savings_usd ?? savings))}</span><span class="comparison__pct">${escapeHtml(formatSignedPct(routed.savings_pct))}</span></td>
            </tr>
            <tr>
              <th scope="row">Untouched</th>
              <td class="cell-num cell-muted">${escapeHtml(formatInt(untouched.session_count || 0))} / ${escapeHtml(formatInt(untouched.call_count || 0))}</td>
              <td class="cell-num cell-muted">${escapeHtml(formatCompact(untouched.total_tokens || 0))}</td>
              <td class="cell-num cell-muted">${escapeHtml(formatUsdSmart(untouched.cost_usd || 0))}</td>
              <td class="cell-num cell-muted">${escapeHtml(formatUsdSmart(untouched.cost_usd || 0))}</td>
              <td class="cell-num comparison-neutral">$0.00</td>
            </tr>
          </tbody>
        </table>
      </div>
      ${excludedHtml}
    `;
    el.results.hidden = false;
  }

  async function runSimulation() {
    if (!state.expanded || !state.insightsOpen || !state.scope) return;
    const sourceModel = el.source ? String(el.source.value || '').trim() : '';
    const role = el.role ? String(el.role.value || 'all').trim() : 'all';
    const destinationModel = el.destination ? String(el.destination.value || '').trim() : '';

    if (!sourceModel) {
      clearResults();
      setError('Select a source model to simulate.');
      return;
    }
    if (!destinationModel) {
      clearResults();
      setError('Select a destination model to simulate.');
      return;
    }

    abortSimulation();
    const gen = state.simGeneration;
    const scope = state.scope;
    const scopeKey = state.scopeKey;
    const controller = typeof AbortController === 'function' ? new AbortController() : null;
    state.simController = controller;
    state.loadingSimulation = true;
    setError('');
    clearResults();
    setStatus('Calculating counterfactual cost…');
    syncControlAvailability();

    try {
      const url = buildSimulationUrl(scope, { sourceModel, destinationModel, role });
      const init = { cache: 'no-store' };
      if (controller) init.signal = controller.signal;
      const res = await fetch(url, init);
      if (gen !== state.simGeneration || scopeKey !== state.scopeKey || !state.expanded || !state.insightsOpen) {
        return;
      }
      if (!res.ok) {
        throw new Error(await readErrorDetail(res));
      }
      const data = await res.json();
      if (gen !== state.simGeneration || scopeKey !== state.scopeKey || !state.expanded || !state.insightsOpen) {
        return;
      }
      setStatus('');
      renderSimulationResult(data);
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      if (gen !== state.simGeneration || scopeKey !== state.scopeKey || !state.expanded || !state.insightsOpen) {
        return;
      }
      setStatus('');
      clearResults();
      const detail = err && err.message ? err.message : 'Request failed';
      setError(`Couldn't run routing simulation: ${detail}`);
    } finally {
      if (state.simController === controller) {
        state.simController = null;
        state.loadingSimulation = false;
      }
      syncControlAvailability();
    }
  }

  function setExpanded(open) {
    const next = Boolean(open);
    state.expanded = next;
    if (el.toggle) {
      el.toggle.setAttribute('aria-expanded', next ? 'true' : 'false');
    }
    if (el.panel) {
      el.panel.hidden = !next;
    }
    if (!next) {
      abortPending();
      return;
    }
    if (!state.scope) {
      setError('');
      clearResults();
      setStatus('Waiting for usage data to load…');
      syncControlAvailability();
      return;
    }
    if (state.loadedScopeKey !== state.scopeKey && state.insightsOpen) {
      loadOptions().catch((err) => console.error('Error loading simulator options:', err));
    } else {
      syncControlAvailability();
    }
  }

  function setInsightsOpen(open) {
    const next = Boolean(open);
    if (state.insightsOpen === next) return;
    state.insightsOpen = next;
    if (!next) {
      abortPending();
      return;
    }
    if (state.expanded && state.scope && state.loadedScopeKey !== state.scopeKey) {
      loadOptions().catch((err) => console.error('Error loading simulator options:', err));
    }
  }

  function setScope(request) {
    const normalized = normalizeScope(request);
    const nextKey = scopeKeyFor(normalized);
    if (nextKey === state.scopeKey) {
      if (canLoadOptions() && state.loadedScopeKey !== state.scopeKey && !state.loadingOptions) {
        loadOptions().catch((err) => console.error('Error loading simulator options:', err));
      }
      return;
    }

    abortPending();
    state.scope = normalized;
    state.scopeKey = nextKey;
    state.loadedScopeKey = null;
    state.options = null;
    resetSelects();
    clearResults();
    setError('');
    setStatus('');
    syncControlAvailability();

    if (canLoadOptions()) {
      loadOptions().catch((err) => console.error('Error loading simulator options:', err));
    }
  }

  function handleSelectionChange() {
    abortSimulation();
    clearResults();
    setError('');
    setStatus('');
    syncControlAvailability();
  }

  function bindUi() {
    if (el.toggle && el.panel) {
      el.toggle.addEventListener('click', () => {
        setExpanded(Boolean(el.panel.hidden));
      });
      el.panel.addEventListener('keydown', (event) => {
        if (event && event.key === 'Escape') {
          setExpanded(false);
          if (typeof el.toggle.focus === 'function') el.toggle.focus();
        }
      });
    }

    if (el.form) {
      el.form.addEventListener('submit', (event) => {
        if (event && typeof event.preventDefault === 'function') event.preventDefault();
        runSimulation().catch((err) => console.error('Error running routing simulation:', err));
      });
    }

    if (el.source) el.source.addEventListener('change', handleSelectionChange);
    if (el.role) el.role.addEventListener('change', handleSelectionChange);
    if (el.destination) el.destination.addEventListener('change', handleSelectionChange);

    if (el.error) {
      el.error.addEventListener('click', (event) => {
        const target = event && event.target;
        const retryBtn = target && typeof target.closest === 'function'
          ? target.closest('[data-action="retry-options"]')
          : (target && target.dataset && target.dataset.action === 'retry-options' ? target : null);
        if (retryBtn) {
          loadOptions().catch((err) => console.error('Error retrying simulator options:', err));
        }
      });
    }
  }

  function init() {
    if (state.initialized) return;
    state.initialized = true;
    cacheElements();
    state.insightsOpen = el.panelInsights ? !el.panelInsights.hidden : true;
    resetSelects();
    syncControlAvailability();
    bindUi();
  }

  init();

  window.DashboardRoutingSimulator = {
    init,
    setScope,
    setInsightsOpen,
    setExpanded,
    abortPending,
    loadOptions,
    runSimulation,
  };
})();
