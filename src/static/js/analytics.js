/**
 * DashboardAnalytics - Analytics snapshot renderer (stats, top sessions,
 * period comparison). Depends on window.DashboardUtils.
 */
(function () {
  'use strict';

  const PROJECTION_PREFIXES = {
    all_run_rate: 'All-time daily average',
    current_month_run_rate: 'Current-month daily average',
    custom_run_rate: 'Selected-range daily average',
    '30d_run_rate': '30-day daily average',
    '7d_run_rate': '7-day daily average',
    '24h_run_rate': '24-hour daily average',
    today_run_rate: "Today's daily average",
  };
  // Rolling presets compare two adjacent elapsed windows, so calendar spans would overlap.
  const ROLLING_WINDOW_NAMES = {
    '24h_run_rate': '24 hours',
    '7d_run_rate': '7 days',
    '30d_run_rate': '30 days',
  };
  const DECOMPOSITION_COMPONENTS = [
    { key: 'sessions', label: 'Sessions' },
    { key: 'calls_per_session', label: 'Calls / session' },
    { key: 'tokens_per_call', label: 'Tokens / call' },
    { key: 'model_mix', label: 'Model mix' },
    { key: 'token_composition', label: 'Token mix' },
    { key: 'caching', label: 'Caching' },
    { key: 'rate_tier', label: 'Rate tier' },
    { key: 'other', label: 'Other' },
  ];
  const DRIVER_LIMIT = 6;
  const DRIVER_MIN_CHANGE = 0.005;
  const DISPLAY_UNITS_PER_DOLLAR = 10000;
  const DISPLAY_UNITS_PER_CENT = 100;

  function projectionBasisLabel(basis, projectionDays) {
    const prefix = PROJECTION_PREFIXES[basis] || 'Filter daily average';
    const rawDays = Number(projectionDays);
    const days = basis === 'current_month_run_rate' && Number.isFinite(rawDays) && rawDays > 0
      ? Math.round(rawDays)
      : 30;
    return `${prefix} × ${days}`;
  }

  function currencyPrecision(amount) {
    return Math.abs(amount) >= 1 ? 2 : 4;
  }

  function formatCurrency(value) {
    const amount = Number(value || 0);
    return window.DashboardUtils.formatUsd(amount, currencyPrecision(amount));
  }

  function formatChange(value) {
    if (value === null || value === undefined || !Number.isFinite(Number(value))) return 'n/a';
    const numericValue = Number(value);
    return `${numericValue > 0 ? '+' : ''}${numericValue.toFixed(1)}%`;
  }

  function formatDay(value, includeYear = false) {
    const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(value || ''));
    if (!match) return String(value || '');
    const date = new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]));
    const options = includeYear
      ? { month: 'short', day: 'numeric', year: 'numeric' }
      : { month: 'short', day: 'numeric' };
    return date.toLocaleDateString('en-US', options);
  }

  function formatDateRange(startDate, endDate) {
    const startMatch = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(startDate || ''));
    const endMatch = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(endDate || ''));
    if (!startMatch && !endMatch) return '';
    if (startMatch && !endMatch) return formatDay(startDate);
    if (!startMatch && endMatch) return formatDay(endDate);
    if (startDate === endDate) return formatDay(startDate);
    const includeYear = startMatch[1] !== endMatch[1];
    return `${formatDay(startDate, includeYear)} – ${formatDay(endDate, includeYear)}`;
  }

  function rollingWindowLabels(analytics) {
    const name = ROLLING_WINDOW_NAMES[analytics?.projection_basis];
    return name ? { current: `Last ${name}`, previous: `Prior ${name}` } : null;
  }

  function signedCount(value) {
    if (value === null || value === undefined || !Number.isFinite(Number(value))) return null;
    const numeric = Math.round(Number(value));
    const sign = numeric < 0 ? '−' : numeric > 0 ? '+' : '';
    return `${sign}${Math.abs(numeric).toLocaleString()}`;
  }

  function signedCompact(value) {
    if (value === null || value === undefined || !Number.isFinite(Number(value))) return null;
    const numeric = Number(value);
    const sign = numeric < 0 ? '−' : numeric > 0 ? '+' : '';
    return `${sign}${window.DashboardUtils.formatCompactNumber(Math.abs(numeric))}`;
  }

  function signedCurrencyDelta(value, currentValue, previousValue) {
    if (value === null || value === undefined || !Number.isFinite(Number(value))) return null;
    const numeric = Number(value);
    const cur = Number(currentValue || 0);
    const prev = Number(previousValue || 0);
    const precision = (Math.abs(numeric) >= 0.01 && Math.abs(cur) >= 1 && Math.abs(prev) >= 1)
      ? 2
      : currencyPrecision(numeric);
    return signedCost(numeric, precision);
  }

  function changeClass(value, lowerIsBetter = false) {
    if (value === null || value === undefined || !Number.isFinite(Number(value)) || Number(value) === 0) {
      return 'comparison-neutral';
    }
    const improved = lowerIsBetter ? Number(value) < 0 : Number(value) > 0;
    return improved ? 'comparison-positive' : 'comparison-negative';
  }

  function resolveEstimateCoverageElement(ctx) {
    if (ctx?.analyticsEstimateCoverage) return ctx.analyticsEstimateCoverage;
    const parent = ctx?.analyticsWindowBadge?.parentElement;
    if (!parent || typeof parent.querySelector !== 'function' || typeof parent.appendChild !== 'function') {
      return null;
    }
    let badge = parent.querySelector('[data-role="estimate-coverage"]');
    if (!badge) {
      const doc = ctx.analyticsWindowBadge.ownerDocument || (typeof document !== 'undefined' ? document : null);
      if (!doc || typeof doc.createElement !== 'function') return null;
      badge = doc.createElement('span');
      badge.className = 'estimate-coverage';
      if (badge.dataset) badge.dataset.role = 'estimate-coverage';
      if (typeof badge.setAttribute === 'function') badge.setAttribute('data-role', 'estimate-coverage');
      parent.appendChild(badge);
    }
    return badge;
  }

  function renderEstimateCoverage(summary, ctx) {
    const el = resolveEstimateCoverageElement(ctx);
    if (!el) return;
    const coverage = summary && typeof summary === 'object' ? summary.estimate_coverage : null;
    if (!coverage || typeof coverage !== 'object') {
      el.hidden = true;
      el.textContent = '';
      if (typeof el.removeAttribute === 'function') el.removeAttribute('title');
      return;
    }
    const { formatCompactNumber } = window.DashboardUtils;
    const estimatedTokens = Number(coverage.estimated_tokens || 0);
    const totalTokens = Number(coverage.total_tokens || 0);
    const unknownTokens = Number(coverage.unknown_tokens || 0);
    const rawPct = coverage.estimated_pct;
    const hasPct = rawPct !== null && rawPct !== undefined && Number.isFinite(Number(rawPct));
    let label;
    if (!hasPct) {
      label = unknownTokens > 0
        ? `Estimate coverage: n/a · ${formatCompactNumber(unknownTokens)} unknown`
        : 'Estimate coverage: n/a';
    } else {
      const pctNum = Number(rawPct);
      const pctText = Number.isInteger(pctNum) ? `${pctNum}%` : `${pctNum.toFixed(1).replace(/\.0$/, '')}%`;
      const base = `${pctText} estimated tokens`;
      label = unknownTokens > 0 ? `${base} · ${formatCompactNumber(unknownTokens)} unknown` : base;
    }
    el.hidden = false;
    el.textContent = label;
    if (typeof el.setAttribute === 'function') {
      el.setAttribute(
        'title',
        `${estimatedTokens.toLocaleString()} estimated / ${totalTokens.toLocaleString()} total tokens (${unknownTokens.toLocaleString()} unknown)`,
      );
    }
  }

  /**
   * Format the secondary analytics snapshot.
   * @param {object} analytics
   * @param {object} summary
   * @param {object} ctx element refs + selectedRangeLabel
   */
  function updateAnalytics(analytics, summary, ctx) {
    const details = analytics && typeof analytics === 'object' ? analytics : {};
    const totals = summary && typeof summary === 'object' ? summary : {};

    if (ctx.analyticsWindowBadge) {
      ctx.analyticsWindowBadge.textContent = ctx.selectedRangeLabel || 'Selected range';
    }
    renderEstimateCoverage(totals, ctx);
    if (ctx.analyticsCallCount) {
      ctx.analyticsCallCount.textContent = Number(totals.call_count || 0).toLocaleString();
    }
    if (ctx.analyticsActiveDays) {
      ctx.analyticsActiveDays.textContent = Number(details.active_days || 0).toLocaleString();
    }
    if (ctx.analyticsMonthlyProjection) {
      const projectionAmount = details.projection_basis === 'current_month_run_rate'
        ? (details.monthly_projection_usd ?? details.projected_30d_usd)
        : (details.projected_30d_usd ?? details.monthly_projection_usd);
      ctx.analyticsMonthlyProjection.textContent = formatCurrency(projectionAmount);
    }
    if (ctx.analyticsProjectionBasis) {
      ctx.analyticsProjectionBasis.textContent = projectionBasisLabel(
        details.projection_basis,
        details.projection_days,
      );
    }

    const peakDay = details.peak_day;
    if (ctx.analyticsPeakDayCost) {
      ctx.analyticsPeakDayCost.textContent = peakDay ? formatCurrency(peakDay.cost_cached_usd) : '$0.00';
    }
    if (ctx.analyticsPeakDayDetail) {
      ctx.analyticsPeakDayDetail.textContent = peakDay
        ? `${formatDay(peakDay.date)}, ${Number(peakDay.call_count || 0).toLocaleString()} calls`
        : 'No daily usage yet';
    }

    updateSessionGroups(details, ctx);
    updateComparison(details, ctx);
  }

  function updateSessionGroups(details, ctx) {
    const { formatCompactNumber } = window.DashboardUtils;
    const { sessionGroupsState, topSessionsTableBody } = ctx;
    const pending = sessionGroupsState === 'loading' || sessionGroupsState === 'error';
    if (ctx.analyticsAvgCost) {
      ctx.analyticsAvgCost.textContent = pending ? '–' : formatCurrency(details.avg_cost_per_session_usd);
    }
    if (ctx.analyticsAvgTokens) {
      ctx.analyticsAvgTokens.textContent = pending
        ? '–'
        : formatCompactNumber(Math.round(Number(details.avg_tokens_per_session || 0)));
    }
    if (pending && topSessionsTableBody) {
      const label = sessionGroupsState === 'error' ? "Couldn't load session details" : 'Loading session details…';
      topSessionsTableBody.innerHTML = `<tr><td colspan="5" class="empty-state">${label}</td></tr>`;
    } else {
      renderTopSessions(topSessionsTableBody, details.top_sessions, formatCurrency, ctx.timezone);
    }
  }

  /**
   * Render only the period comparison and spend-drivers sections.
   */
  function updateComparison(analytics, ctx) {
    const { escapeHtml, formatCompactNumber } = window.DashboardUtils;
    const details = analytics && typeof analytics === 'object' ? analytics : {};
    const comparison = details.comparison;
    const comparisonState = ctx && ctx.comparisonState;
    renderSpendDrivers(comparison, ctx, rollingWindowLabels(details));

    const current = comparison?.current || {};
    const previous = comparison?.previous || {};
    const delta = comparison?.delta || {};
    const changePct = comparison?.change_pct || {};
    const rolling = comparison ? rollingWindowLabels(details) : null;
    const currentRange = rolling ? '' : formatDateRange(current.start_date, current.end_date);
    const previousRange = rolling ? '' : formatDateRange(previous.start_date, previous.end_date);
    const currentHeading = rolling ? rolling.current : 'Current';
    const previousHeading = rolling ? rolling.previous : 'Previous';

    if (ctx.comparisonSubtitle) {
      if (comparison) {
        if (rolling) {
          ctx.comparisonSubtitle.textContent = `${rolling.current} vs ${rolling.previous}`;
        } else if (currentRange && previousRange) {
          ctx.comparisonSubtitle.textContent = `${currentRange} compared with the ${comparison.label} (${previousRange})`;
        } else if (previousRange) {
          ctx.comparisonSubtitle.textContent = `Compared with the ${comparison.label} (${previousRange})`;
        } else {
          ctx.comparisonSubtitle.textContent = `Compared with the ${comparison.label}`;
        }
      } else if (comparisonState === 'loading') {
        ctx.comparisonSubtitle.textContent = 'Compared with the previous period';
      } else if (comparisonState === 'error') {
        ctx.comparisonSubtitle.textContent = "Couldn't load comparison";
      } else {
        ctx.comparisonSubtitle.textContent = 'Select a preset range to compare usage';
      }
    }
    if (!ctx.comparisonContent) return;
    if (!comparison) {
      const message = comparisonState === 'loading'
        ? 'Loading comparison…'
        : comparisonState === 'error'
          ? "Couldn't load comparison"
          : 'No comparison available for this range.';
      ctx.comparisonContent.innerHTML = `<p class="comparison__empty">${message}</p>`;
      return;
    }

    const hasSessionMetric = (
      current.session_count !== undefined
      || previous.session_count !== undefined
      || delta.session_count !== undefined
      || changePct.session_count !== undefined
    );
    const hasCostPerSessionMetric = (
      current.cost_per_session_usd !== undefined
      || previous.cost_per_session_usd !== undefined
      || delta.cost_per_session_usd !== undefined
      || changePct.cost_per_session_usd !== undefined
    );
    const currentHasSessions = current.session_count === undefined || Number(current.session_count) > 0;
    const previousHasSessions = previous.session_count === undefined || Number(previous.session_count) > 0;
    const currentCostPerSessionAvailable = currentHasSessions && current.cost_per_session_usd != null && Number.isFinite(Number(current.cost_per_session_usd));
    const previousCostPerSessionAvailable = previousHasSessions && previous.cost_per_session_usd != null && Number.isFinite(Number(previous.cost_per_session_usd));
    const bothCostPerSessionAvailable = currentCostPerSessionAvailable && previousCostPerSessionAvailable;

    const comparisonRows = [
      {
        label: 'Est. cost',
        current: formatCurrency(current.cost_cached_usd),
        previous: formatCurrency(previous.cost_cached_usd),
        deltaText: signedCurrencyDelta(delta.cost_cached_usd, current.cost_cached_usd, previous.cost_cached_usd),
        change: changePct.cost_cached_usd,
        lowerIsBetter: true,
      },
      {
        label: 'Tokens',
        current: formatCompactNumber(current.total_tokens || 0),
        previous: formatCompactNumber(previous.total_tokens || 0),
        deltaText: signedCompact(delta.total_tokens),
        change: changePct.total_tokens,
      },
      ...(hasSessionMetric ? [{
        label: 'Sessions',
        current: Number(current.session_count || 0).toLocaleString(),
        previous: Number(previous.session_count || 0).toLocaleString(),
        deltaText: signedCount(delta.session_count),
        change: changePct.session_count,
      }] : []),
      ...(hasCostPerSessionMetric ? [{
        label: 'Cost / session',
        current: currentCostPerSessionAvailable ? formatCurrency(current.cost_per_session_usd) : '–',
        previous: previousCostPerSessionAvailable ? formatCurrency(previous.cost_per_session_usd) : '–',
        deltaText: bothCostPerSessionAvailable
          ? signedCurrencyDelta(delta.cost_per_session_usd, current.cost_per_session_usd, previous.cost_per_session_usd)
          : null,
        change: bothCostPerSessionAvailable ? changePct.cost_per_session_usd : null,
        lowerIsBetter: true,
      }] : []),
      {
        label: 'API calls',
        current: Number(current.call_count || 0).toLocaleString(),
        previous: Number(previous.call_count || 0).toLocaleString(),
        deltaText: signedCount(delta.call_count),
        change: changePct.call_count,
      },
    ];

    const hasPreviousUsage = (
      Number(previous.cost_cached_usd || 0) > 0
      || Number(previous.total_tokens || 0) > 0
      || Number(previous.call_count || 0) > 0
      || Number(previous.session_count || 0) > 0
    );
    const captionText = rolling
      ? `${rolling.current} compared with ${rolling.previous}`
      : currentRange && previousRange
      ? `Current period (${currentRange}) compared with ${comparison.label} (${previousRange})`
      : 'Current period compared with the previous period';

    ctx.comparisonContent.innerHTML = `
      <div class="table-scroll" role="region" aria-label="Period comparison table" tabindex="0">
        <table class="data-table">
          <caption class="visually-hidden">${escapeHtml(captionText)}</caption>
          <thead>
            <tr>
              <th scope="col">Metric</th>
              <th scope="col" class="cell-right">${escapeHtml(currentHeading)}${currentRange ? `<span class="comparison__range">${escapeHtml(currentRange)}</span>` : ''}</th>
              <th scope="col" class="cell-right">${escapeHtml(previousHeading)}${previousRange ? `<span class="comparison__range">${escapeHtml(previousRange)}</span>` : ''}</th>
              <th scope="col" class="cell-right">Change</th>
            </tr>
          </thead>
          <tbody>
            ${comparisonRows.map((row) => `
              <tr>
                <th scope="row" class="comparison__metric">${row.label}</th>
                <td class="cell-num">${row.current}</td>
                <td class="cell-num cell-muted">${row.previous}</td>
                <td class="cell-num ${changeClass(row.change, row.lowerIsBetter)}">${row.deltaText ? `<span class="comparison__delta">${escapeHtml(row.deltaText)}</span>` : ''}<span class="comparison__pct">${escapeHtml(formatChange(row.change))}</span></td>
              </tr>
            `).join('')}
          </tbody>
        </table>
      </div>
      ${hasPreviousUsage ? '' : '<p class="comparison__note">No usage recorded in the previous period.</p>'}
    `;
  }

  function roundCost(amount, precision) {
    // Costs come from the API rounded to millionths of a dollar.
    const micros = Math.round(Math.abs(amount) * 1e6);
    return Math.sign(amount) * Math.round(micros / (10 ** (6 - precision))) / (10 ** precision);
  }

  function roundedDriverUnits(delta) {
    const micros = Math.round(Math.abs(delta) * 1e6);
    const precision = currencyPrecision(delta);
    const step = precision === 2 ? DISPLAY_UNITS_PER_CENT : 1;
    const steps = Math.round(micros / (step * 100));
    return {
      amount: Math.sign(delta) * steps * step,
      step,
    };
  }

  function reconcileDriverAmounts(rows, target) {
    const total = rows.reduce((sum, row) => {
      const { amount, step } = roundedDriverUnits(row.delta);
      row.amount = amount;
      row.step = step;
      row.precision = currencyPrecision(amount / DISPLAY_UNITS_PER_DOLLAR);
      return sum + amount;
    }, 0);
    const balance = target - total;
    const direction = Math.sign(balance);
    if (!direction) return 0;
    const microsPerUnit = 1e6 / DISPLAY_UNITS_PER_DOLLAR;
    const roundingRoom = (row) => direction * (Math.round(row.delta * 1e6) - row.amount * microsPerUnit);
    const canAdjust = (row, remaining) => {
      if (row.step > remaining) return false;
      const next = row.amount + direction * row.step;
      if (next === 0 || Math.sign(next) !== Math.sign(row.delta)) return false;
      if (currencyPrecision(next / DISPLAY_UNITS_PER_DOLLAR) !== row.precision) return false;
      return next % (row.precision === 2 ? DISPLAY_UNITS_PER_CENT : 1) === 0;
    };
    const ordered = rows
      .filter((row) => row.delta && roundingRoom(row) > 0)
      .sort((a, b) => roundingRoom(b) - roundingRoom(a));
    let left = Math.abs(balance);
    for (const row of ordered) {
      if (!left) break;
      if (!canAdjust(row, left)) continue;
      row.amount += direction * row.step;
      left -= row.step;
    }
    return direction * left;
  }

  function signedCost(amount, precision = currencyPrecision(amount)) {
    const sign = amount < 0 ? '−' : amount > 0 ? '+' : '';
    return `${sign}${window.DashboardUtils.formatUsd(Math.abs(amount), precision)}`;
  }

  function hasModelUsage(row) {
    return Number(row?.total_tokens) > 0 || Number(row?.call_count) > 0;
  }

  function precisionForUnits(units) {
    return units % DISPLAY_UNITS_PER_CENT ? 4 : currencyPrecision(units / DISPLAY_UNITS_PER_DOLLAR);
  }

  function decompositionTargetUnits(comparison) {
    const cur = Number(comparison?.current?.cost_cached_usd || 0);
    const prev = Number(comparison?.previous?.cost_cached_usd || 0);
    const rawDelta = comparison?.delta?.cost_cached_usd;
    const deltaCost = (rawDelta !== null && rawDelta !== undefined && Number.isFinite(Number(rawDelta)))
      ? Number(rawDelta)
      : (cur - prev);
    const targetPrecision = (
      (Math.abs(deltaCost) >= 0.01 && Math.abs(cur) >= 1 && Math.abs(prev) >= 1)
      || Math.abs(deltaCost) >= 1
    )
      ? 2
      : currencyPrecision(deltaCost);
    // Round from integer micros so half-cent boundaries don't depend on float error.
    const micros = Math.round(Math.abs(deltaCost) * 1e6);
    const rounded = Math.sign(deltaCost) * Math.round(micros / (10 ** (6 - targetPrecision)));
    return rounded * (targetPrecision === 2 ? DISPLAY_UNITS_PER_CENT : 1);
  }

  function buildSpendDecompositionHtml(comparison) {
    const decomposition = comparison?.decomposition;
    if (!decomposition || typeof decomposition !== 'object') return '';
    const rawComponents = decomposition.components;
    if (!rawComponents || typeof rawComponents !== 'object') {
      if (decomposition.cost_complete !== false) return '';
    }

    const { escapeHtml } = window.DashboardUtils;
    const target = decompositionTargetUnits(comparison);
    const activeRows = DECOMPOSITION_COMPONENTS
      .map(({ key, label }) => {
        const raw = Number(rawComponents?.[key] || 0);
        const delta = Number.isFinite(raw) ? roundCost(raw, 6) : 0;
        return { key, label, delta };
      })
      .filter((row) => row.delta !== 0 && roundedDriverUnits(row.delta).amount !== 0)
      .sort((a, b) => {
        if (a.key === 'other' && b.key !== 'other') return 1;
        if (b.key === 'other' && a.key !== 'other') return -1;
        return Math.abs(b.delta) - Math.abs(a.delta);
      });

    const partialWarning = decomposition.cost_complete === false
      ? '<p class="drivers__warning" role="note">Partial pricing: some usage lacks catalog rates, so totals and factor contributions reflect priced usage only.</p>'
      : '';

    if (!activeRows.length && !target) {
      if (!partialWarning) return '';
      return `<div class="drivers__decomposition" data-role="spend-explanation">${partialWarning}</div>`;
    }

    const leftover = activeRows.length ? reconcileDriverAmounts(activeRows, target) : target;
    const visibleRows = activeRows.filter((row) => row.amount !== 0);
    const maxAmount = Math.max(...visibleRows.map((row) => Math.abs(row.amount)), Math.abs(leftover || 0), 1);
    const formatUnits = (units) => signedCost(units / DISPLAY_UNITS_PER_DOLLAR, precisionForUnits(units));

    return `
      <div class="drivers__decomposition" data-role="spend-explanation">
        ${partialWarning}
        <div class="table-scroll" role="region" aria-label="Spend explanation by factor" tabindex="0">
          <table class="data-table drivers drivers--factors">
            <caption class="visually-hidden">Additive spend attribution across usage factors compared with the previous period</caption>
            <thead><tr>
              <th scope="col">Factor</th>
              <th scope="col" class="cell-right">Contribution</th>
            </tr></thead>
            <tbody>
              ${visibleRows.map((row) => {
                const direction = row.amount > 0 ? 'increase' : 'decrease';
                return `<tr>
                  <th scope="row" class="drivers__factor">${escapeHtml(row.label)}</th>
                  <td class="cell-num"><div class="drivers__change">
                    <span class="drivers__track" aria-hidden="true"><span class="drivers__bar drivers__bar--${direction}" style="width:${Math.abs(row.amount) / maxAmount * 50}%"></span></span>
                    <span class="drivers__amount ${changeClass(row.amount, true)}">${escapeHtml(formatUnits(row.amount))}</span>
                  </div></td>
                </tr>`;
              }).join('')}
              ${leftover ? `<tr class="drivers__remainder">
                <th scope="row">${visibleRows.length ? 'Rounding' : 'Other'}</th>
                <td class="cell-num"><span class="drivers__amount">${escapeHtml(formatUnits(leftover))}</span></td>
              </tr>` : ''}
            </tbody>
            <tfoot><tr>
              <th scope="row">Net change</th>
              <td class="cell-num"><span class="drivers__amount">${escapeHtml(formatUnits(target))}</span></td>
            </tr></tfoot>
          </table>
        </div>
        <p class="drivers__method">Additive attribution across usage factors (not causal). Reflects current catalog rates and reported amounts, not historical rates.</p>
      </div>`;
  }

  function renderSpendDrivers(comparison, ctx, rolling = null) {
    const { driversSubtitle: subtitle, driversContent: content, comparisonState } = ctx;
    if (!content) return;
    if (subtitle) {
      if (comparison && rolling) {
        subtitle.textContent = `Change in estimated cost by model: ${rolling.current} vs ${rolling.previous}`;
      } else if (comparison) {
        subtitle.textContent = `Change in estimated cost by model, compared with the ${comparison.label}`;
      } else if (comparisonState === 'loading') {
        subtitle.textContent = 'Comparing spend by model…';
      } else if (comparisonState === 'error') {
        subtitle.textContent = '';
      } else {
        subtitle.textContent = 'Select a preset range to compare spend by model';
      }
    }
    if (!comparison) {
      const message = comparisonState === 'loading'
        ? 'Loading comparison…'
        : comparisonState === 'error'
          ? "Couldn't load comparison"
          : 'All time has no previous period. Choose a preset or custom range to see what moved spend.';
      content.innerHTML = `<p class="comparison__empty">${message}</p>`;
      return;
    }

    const { escapeHtml, isSharedModel, modelDisplayName, toolDotHtml, toolLabel } = window.DashboardUtils;
    const before = new Map((comparison.previous?.models || []).map((row) => [row.key, row]));
    const now = new Map((ctx.models || []).map((row) => [row.key, row]));
    const keys = new Set([...now.keys(), ...before.keys()]);
    const rows = [...keys].map((key) => {
      const current = now.get(key);
      const previous = before.get(key);
      const currentCost = Number(current?.est_cost_cached_usd || 0);
      const previousCost = Number(previous?.cost_cached_usd || 0);
      return {
        model: current || previous, attribution: isSharedModel(previous) ? previous : current || previous,
        now: currentCost, before: previousCost,
        usedNow: hasModelUsage(current),
        usedBefore: hasModelUsage(previous),
        delta: roundCost(currentCost - previousCost, 6),
      };
    }).sort((a, b) => Math.abs(b.delta) - Math.abs(a.delta));
    const decompositionHtml = buildSpendDecompositionHtml(comparison);
    const currentTotal = formatCurrency(comparison.current?.cost_cached_usd);
    const previousTotal = formatCurrency(comparison.previous?.cost_cached_usd);
    const target = decompositionTargetUnits(comparison);
    const top = rows.slice(0, DRIVER_LIMIT)
      .filter((row) => Math.abs(row.delta) >= DRIVER_MIN_CHANGE && roundedDriverUnits(row.delta).amount !== 0);
    if (!top.length && !target) {
      content.innerHTML = `${decompositionHtml}<p class="comparison__empty">Spend by model didn't change.</p>`;
      return;
    }

    const rest = rows.slice(top.length).filter((row) => row.delta !== 0);
    const remainder = rest.reduce((sum, row) => {
      sum.now += row.now;
      sum.before += row.before;
      sum.delta += row.delta;
      return sum;
    }, { now: 0, before: 0, delta: 0 });
    remainder.delta = roundCost(remainder.delta, 6);
    const showRemainder = rest.length > 0 && roundedDriverUnits(remainder.delta).amount !== 0;
    const leftover = reconcileDriverAmounts(showRemainder ? [...top, remainder] : top, target);
    const net = target / DISPLAY_UNITS_PER_DOLLAR;
    const netPrecision = precisionForUnits(target);
    const max = Math.abs(top[0]?.delta ?? 0);
    const amount = (row) => (
      `<span class="drivers__amount">${signedCost(row.amount / DISPLAY_UNITS_PER_DOLLAR, precisionForUnits(row.amount))}</span>`
    );
    const prices = (current, previous) => `<td class="cell-num">${current}</td>
      <td class="cell-num cell-muted drivers__before">${previous}</td>`;
    content.innerHTML = `
      ${decompositionHtml}
      <div class="table-scroll" role="region" aria-label="Spend change by model table" tabindex="0">
        <table class="data-table drivers">
          <caption class="visually-hidden">Change in estimated cost by model compared with the previous period</caption>
          <thead><tr>
            <th scope="col">Model</th>
            <th scope="col" class="cell-right">Change</th>
            <th scope="col" class="cell-right">Now</th>
            <th scope="col" class="cell-right drivers__before">Before</th>
          </tr></thead>
          <tbody>
            ${top.map((row) => {
              const model = modelDisplayName(row.model.model);
              const status = row.usedNow === row.usedBefore ? '' : row.usedNow ? ', new this period' : ', not used this period';
              const direction = row.delta > 0 ? 'increase' : 'decrease';
              return `<tr>
                <th scope="row" class="drivers__model">
                  ${toolDotHtml(row.attribution)} <span class="drivers__name">${escapeHtml(model)}</span>
                  <span class="drivers__tool">${escapeHtml(toolLabel(row.attribution) + status)}</span>
                </th>
                <td class="cell-num"><div class="drivers__change">
                  <span class="drivers__track" aria-hidden="true"><span class="drivers__bar drivers__bar--${direction}" style="width:${Math.abs(row.delta) / max * 50}%"></span></span>
                  ${amount(row)}
                </div></td>
                ${prices(row.now === 0 ? '–' : formatCurrency(row.now), row.before === 0 ? '–' : formatCurrency(row.before))}
              </tr>`;
            }).join('')}
            ${showRemainder ? `<tr class="drivers__remainder">
              <th scope="row">${rest.length} other ${rest.length === 1 ? 'model' : 'models'}</th>
              <td class="cell-num">${amount(remainder)}</td>
              ${prices(formatCurrency(remainder.now), formatCurrency(remainder.before))}
            </tr>` : ''}
            ${leftover ? `<tr class="drivers__remainder">
              <th scope="row">${rows.length ? 'Rounding' : 'Unattributed'}</th>
              <td class="cell-num">${amount({ amount: leftover })}</td>
              ${prices('–', '–')}
            </tr>` : ''}
          </tbody>
          <tfoot><tr>
            <th scope="row">Net change</th>
            <td class="cell-num"><span class="drivers__amount">${signedCost(net, netPrecision)}</span></td>
            ${prices(currentTotal, previousTotal)}
          </tr></tfoot>
        </table>
      </div>`;
  }

  /**
   * Render the five highest-cost sessions in the current view.
   */
  function renderTopSessions(tbody, sessions, formatCurrency, timezone = '') {
    if (!tbody) return;
    const {
      formatDateTime,
      providerBadge,
      escapeHtml,
      tokenProvenance,
      provenanceLabel,
      EST_TOOLTIP,
    } = window.DashboardUtils;

    const sessionList = (Array.isArray(sessions) ? sessions : []).filter((session) => session && typeof session === 'object');
    if (sessionList.length === 0) {
      tbody.innerHTML = '<tr><td colspan="5" class="empty-state">No session cost data in this period</td></tr>';
      return;
    }

    function renderSessionRow(session, rowClass = '', isDetail = false) {
      const tool = String(session.tool || '');
      const badge = providerBadge(tool);
      const provenance = tokenProvenance(session);
      const est = provenance !== 'reported';
      const estBadge = est
        ? `<span class="chip" title="${escapeHtml(EST_TOOLTIP)}" aria-label="${escapeHtml(provenanceLabel(session))} token provenance">${escapeHtml(provenanceLabel(session))}</span>`
        : '';
      const tokTitle = est ? ` title="${escapeHtml(EST_TOOLTIP)}"` : '';
      const tokPrefix = est ? '~' : '';
      const costStatus = String(session.pricing_status || session.cost_source || '').toLowerCase();
      const costAvailable = (
        session.cost_available === true
        || (session.cost_available !== false
          && session.cost_cached_usd != null
          && !['unknown', 'unpriced', 'ambiguous'].includes(costStatus))
      );
      const costText = costAvailable
        ? `${tokPrefix}${formatCurrency(session.cost_cached_usd)}`
        : '<span class="cost-unavailable" aria-label="Cost unavailable">–</span>';
      const costTitle = costAvailable ? tokTitle : ' title="Cost unavailable: no catalog rate"';
      const partialCost = costAvailable && session.cost_partial === true
        ? ' <span class="chip" title="Cost shown for the priced portion of this usage">partial</span>'
        : '';
      const title = escapeHtml(String(session.title || 'Untitled session'));
      const model = escapeHtml(String(session.model || (isDetail ? '' : 'unknown')));
      const activity = isDetail ? '' : formatDateTime(
        session.activity_at || session.created_at || session.start_time,
        timezone,
      );
      return `
        <tr${rowClass ? ` class="${rowClass}"` : ''}>
          <td>
            <strong class="session-title insight-session-title" title="${title}">${title}</strong>
            ${isDetail ? '' : `<span class="cell-sub">${escapeHtml(activity)}</span>`}
          </td>
          <td><div class="model-cell__meta"><span class="${badge.className}">${badge.text}</span>${estBadge}${costAvailable ? '' : '<span class="chip">unpriced</span>'}</div></td>
          <td>${model}</td>
          <td class="cell-num"${tokTitle}>${tokPrefix}${Number(session.total_tokens || 0).toLocaleString()}</td>
          <td class="cell-num${costAvailable ? '' : ' cell-muted'}"${costTitle}>${costText}${partialCost}</td>
        </tr>
      `;
    }

    tbody.innerHTML = sessionList.map((session) => {
      const breakdown = Array.isArray(session.breakdown)
        ? session.breakdown.filter((detail) => detail && typeof detail === 'object')
        : [];
      const main = renderSessionRow(session, breakdown.length ? 'session-row--parent' : '');
      const details = breakdown.map((detail, index) => {
        const last = index === breakdown.length - 1;
        const rowClass = last ? 'session-row--detail session-row--last-detail' : 'session-row--detail';
        return renderSessionRow(detail, rowClass, true);
      });
      return main + details.join('');
    }).join('');
  }

  window.DashboardAnalytics = {
    updateAnalytics,
    updateComparison,
    updateSessionGroups,
  };
})();
