/**
 * DashboardAnalytics - Analytics snapshot renderer (stats, top sessions,
 * period comparison). Depends on window.DashboardUtils.
 */
(function () {
  'use strict';

  const PROJECTION_LABELS = {
    all_run_rate: 'All-time daily average × 30',
    current_month_run_rate: 'Current-month daily average × 30',
    custom_run_rate: 'Selected-range daily average × 30',
    '30d_run_rate': '30-day daily average × 30',
    '7d_run_rate': '7-day daily average × 30',
    '24h_run_rate': '24-hour daily average × 30',
  };
  const DRIVER_LIMIT = 6;
  const DRIVER_MIN_CHANGE = 0.005;
  const DISPLAY_UNITS_PER_DOLLAR = 10000;
  const DISPLAY_UNITS_PER_CENT = 100;

  function projectionBasisLabel(basis) {
    return PROJECTION_LABELS[basis] || 'Filter daily average × 30';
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

  function changeClass(value, lowerIsBetter = false) {
    if (value === null || value === undefined || !Number.isFinite(Number(value)) || Number(value) === 0) {
      return 'comparison-neutral';
    }
    const improved = lowerIsBetter ? Number(value) < 0 : Number(value) > 0;
    return improved ? 'comparison-positive' : 'comparison-negative';
  }

  /**
   * Format the secondary analytics snapshot.
   * @param {object} analytics
   * @param {object} summary
   * @param {object} ctx element refs + selectedRangeLabel
   */
  function updateAnalytics(analytics, summary, ctx) {
    const { formatCompactNumber } = window.DashboardUtils;
    const details = analytics && typeof analytics === 'object' ? analytics : {};
    const totals = summary && typeof summary === 'object' ? summary : {};
    const formatDay = (value) => {
      const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(value || ''));
      if (!match) return String(value || '');
      const date = new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]));
      return date.toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
    };

    if (ctx.analyticsWindowBadge) {
      ctx.analyticsWindowBadge.textContent = ctx.selectedRangeLabel || 'Selected range';
    }
    if (ctx.analyticsCallCount) {
      ctx.analyticsCallCount.textContent = Number(totals.call_count || 0).toLocaleString();
    }
    if (ctx.analyticsActiveDays) {
      ctx.analyticsActiveDays.textContent = Number(details.active_days || 0).toLocaleString();
    }
    if (ctx.analyticsAvgCost) {
      ctx.analyticsAvgCost.textContent = formatCurrency(details.avg_cost_per_session_usd);
    }
    if (ctx.analyticsAvgTokens) {
      ctx.analyticsAvgTokens.textContent = formatCompactNumber(Math.round(Number(details.avg_tokens_per_session || 0)));
    }
    if (ctx.analyticsMonthlyProjection) {
      ctx.analyticsMonthlyProjection.textContent = formatCurrency(
        details.projected_30d_usd ?? details.monthly_projection_usd
      );
    }
    if (ctx.analyticsProjectionBasis) {
      ctx.analyticsProjectionBasis.textContent = projectionBasisLabel(details.projection_basis);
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

    renderTopSessions(
      ctx.topSessionsTableBody,
      details.top_sessions || [],
      formatCurrency,
      ctx.timezone,
    );

    updateComparison(details, ctx);
  }

  /**
   * Render only the period comparison and spend-drivers sections.
   */
  function updateComparison(analytics, ctx) {
    const { formatCompactNumber } = window.DashboardUtils;
    const details = analytics && typeof analytics === 'object' ? analytics : {};
    const comparison = details.comparison;
    const comparisonState = ctx && ctx.comparisonState;
    renderSpendDrivers(comparison, ctx);
    if (ctx.comparisonSubtitle) {
      if (comparison) {
        ctx.comparisonSubtitle.textContent = `Compared with the ${comparison.label}`;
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

    const comparisonRows = [
      {
        label: 'Est. cost',
        current: formatCurrency(comparison.current?.cost_cached_usd),
        previous: formatCurrency(comparison.previous?.cost_cached_usd),
        change: comparison.change_pct?.cost_cached_usd,
        lowerIsBetter: true,
      },
      {
        label: 'Tokens',
        current: formatCompactNumber(comparison.current?.total_tokens || 0),
        previous: formatCompactNumber(comparison.previous?.total_tokens || 0),
        change: comparison.change_pct?.total_tokens,
      },
      {
        label: 'API calls',
        current: Number(comparison.current?.call_count || 0).toLocaleString(),
        previous: Number(comparison.previous?.call_count || 0).toLocaleString(),
        change: comparison.change_pct?.call_count,
      },
    ];
    ctx.comparisonContent.innerHTML = `
      <div class="table-scroll" role="region" aria-label="Period comparison table" tabindex="0">
        <table class="data-table">
          <caption class="visually-hidden">Current period compared with the previous period</caption>
          <thead>
            <tr>
              <th scope="col">Metric</th>
              <th scope="col" class="cell-right">Current</th>
              <th scope="col" class="cell-right">Previous</th>
              <th scope="col" class="cell-right">Change</th>
            </tr>
          </thead>
          <tbody>
            ${comparisonRows.map((row) => `
              <tr>
                <th scope="row" class="comparison__metric">${row.label}</th>
                <td class="cell-num">${row.current}</td>
                <td class="cell-num cell-muted">${row.previous}</td>
                <td class="cell-num ${changeClass(row.change, row.lowerIsBetter)}">${formatChange(row.change)}</td>
              </tr>
            `).join('')}
          </tbody>
        </table>
      </div>
    `;
  }

  function roundCost(amount, precision) {
    // Costs come from the API rounded to millionths of a dollar.
    const micros = Math.round(Math.abs(amount) * 1e6);
    return Math.sign(amount) * Math.round(micros / (10 ** (6 - precision))) / (10 ** precision);
  }

  function displayedCostUnits(formatted) {
    return Math.round(Number(formatted.replace(/[$,]/g, '')) * DISPLAY_UNITS_PER_DOLLAR);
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

  function renderSpendDrivers(comparison, ctx) {
    const { driversSubtitle: subtitle, driversContent: content, comparisonState } = ctx;
    if (!content) return;
    if (subtitle) {
      if (comparison) {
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
    const currentTotal = formatCurrency(comparison.current?.cost_cached_usd);
    const previousTotal = formatCurrency(comparison.previous?.cost_cached_usd);
    const target = displayedCostUnits(currentTotal) - displayedCostUnits(previousTotal);
    const top = rows.slice(0, DRIVER_LIMIT)
      .filter((row) => Math.abs(row.delta) >= DRIVER_MIN_CHANGE && roundedDriverUnits(row.delta).amount !== 0);
    if (!top.length && !target) {
      content.innerHTML = '<p class="comparison__empty">Spend by model didn\'t change.</p>';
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
    const precisionForUnits = (units) => (
      units % DISPLAY_UNITS_PER_CENT ? 4 : currencyPrecision(units / DISPLAY_UNITS_PER_DOLLAR)
    );
    const net = target / DISPLAY_UNITS_PER_DOLLAR;
    const netPrecision = precisionForUnits(target);
    const max = Math.abs(top[0]?.delta ?? 0);
    const amount = (row) => (
      `<span class="drivers__amount">${signedCost(row.amount / DISPLAY_UNITS_PER_DOLLAR, precisionForUnits(row.amount))}</span>`
    );
    const prices = (current, previous) => `<td class="cell-num">${current}</td>
      <td class="cell-num cell-muted drivers__before">${previous}</td>`;
    content.innerHTML = `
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
  };
})();
