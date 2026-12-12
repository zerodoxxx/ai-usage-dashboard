/**
 * DashboardAllocationTargets - User-configurable model allocation targets.
 * Generalizes the Haiku share readout to support custom model selections and
 * percentage target bands, persisted in per-browser localStorage.
 */
(function () {
  'use strict';

  const STORAGE_KEY = 'aiud.allocationTarget';
  const BASIS_STORAGE_KEY = 'aiud.haikuShareCache';
  const SPARK_POINTS = 14;
  const SPARK_WIDTH = 96;
  const SPARK_HEIGHT = 28;

  let currentTarget = null;
  let lastPayload = {};
  let initialized = false;

  function utils() {
    return window.DashboardUtils || {};
  }

  function byId(id) {
    return document.getElementById(id);
  }

  function num(value) {
    const n = Number(value);
    return Number.isFinite(n) ? n : 0;
  }

  function defaultTarget() {
    const def = utils().ALLOCATION_TARGET_DEFAULT;
    if (def) {
      return { preset: def.preset, models: [...def.models], minPct: def.minPct, maxPct: def.maxPct };
    }
    return { preset: 'haiku', models: [], minPct: 60, maxPct: 70 };
  }

  function loadTarget() {
    const normalize = utils().normalizeAllocationTarget;
    try {
      const raw = window.localStorage && window.localStorage.getItem(STORAGE_KEY);
      if (!raw) return defaultTarget();
      const parsed = JSON.parse(raw);
      return normalize ? normalize(parsed) : defaultTarget();
    } catch {
      return defaultTarget();
    }
  }

  function saveTarget(target) {
    try {
      if (window.localStorage) {
        window.localStorage.setItem(STORAGE_KEY, JSON.stringify(target));
      }
    } catch {
      /* Ignore storage quota or privacy-mode errors. */
    }
  }

  function getTarget() {
    if (!currentTarget) currentTarget = loadTarget();
    return { ...currentTarget, models: [...currentTarget.models] };
  }

  function isExcludeCache() {
    const basisGroup = byId('haiku-basis');
    if (basisGroup && typeof basisGroup.querySelectorAll === 'function') {
      const buttons = basisGroup.querySelectorAll('[data-basis]');
      for (const btn of buttons) {
        if (btn.getAttribute && btn.getAttribute('aria-checked') === 'true') {
          return btn.dataset && btn.dataset.basis === 'exclude';
        }
      }
    }
    try {
      return Boolean(window.localStorage && window.localStorage.getItem(BASIS_STORAGE_KEY) === 'exclude');
    } catch {
      return false;
    }
  }

  function shareTokens(row, excludeCache) {
    return num(row && row.total_tokens) - (excludeCache ? num(row && row.cached_input) : 0);
  }

  function formatPctLabel(value) {
    const rounded = Math.round(num(value) * 10) / 10;
    return Number.isInteger(rounded) ? String(rounded) : rounded.toFixed(1);
  }

  function targetLabel(target) {
    if (target.preset !== 'custom' || !target.models.length) {
      return 'Haiku share';
    }
    if (target.models.length === 1) {
      return `${target.models[0]} share`;
    }
    return `${target.models.length} models share`;
  }

  function usesClaudeDenominator(target) {
    if (target.preset !== 'custom' || !target.models.length) return true;
    const { modelTier } = utils();
    if (!modelTier) return true;
    return target.models.every((name) => Boolean(modelTier(name)));
  }

  function renderSparkline(mount, values, band) {
    if (!mount) return;
    const series = values.slice(-SPARK_POINTS).map((v) => (v === null ? null : num(v)));
    if (!series.some((v) => v !== null)) {
      mount.innerHTML = '';
      return;
    }
    const padX = 3;
    const padTop = 3.5;
    const padBottom = 3.5;
    const plotHeight = SPARK_HEIGHT - padTop - padBottom;
    const step = series.length > 1 ? (SPARK_WIDTH - padX * 2) / (series.length - 1) : 0;
    const y = (value) => padTop + plotHeight - value * plotHeight;

    const segments = [];
    let segment = [];
    series.forEach((value, index) => {
      if (value === null) {
        segment = [];
        return;
      }
      if (!segment.length) segments.push(segment);
      const x = series.length > 1 ? padX + index * step : SPARK_WIDTH - padX;
      segment.push([x.toFixed(2), y(value).toFixed(2)]);
    });

    const [lastX, lastY] = segments.at(-1).at(-1);
    const lines = segments.filter((pts) => pts.length > 1).map((pts) => pts.join(' '));
    const area = !series.includes(null) && lines.length
      ? `<path d="M${segments[0][0][0]},${SPARK_HEIGHT} L${lines[0].replace(/ /g, ' L')} L${lastX},${SPARK_HEIGHT} Z" fill="currentColor" fill-opacity="0.1" stroke="none"></path>`
      : '';
    const targetBand = band
      ? `<rect class="spark-band" y="${y(band[1]).toFixed(2)}" width="${SPARK_WIDTH}" height="${(y(band[0]) - y(band[1])).toFixed(2)}"></rect>`
      : '';
    const stroke = lines
      .map((line) => `<polyline points="${line}" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"></polyline>`)
      .join('');
    const isolated = segments
      .slice(0, -1)
      .filter((pts) => pts.length === 1)
      .map(([[cx, cy]]) => `<circle cx="${cx}" cy="${cy}" r="0.75" fill="currentColor"></circle>`)
      .join('');
    mount.innerHTML = `<svg class="spark-svg spark-svg--tokens" width="${SPARK_WIDTH}" height="${SPARK_HEIGHT}" viewBox="0 0 ${SPARK_WIDTH} ${SPARK_HEIGHT}" aria-hidden="true" focusable="false">${targetBand}${area}${stroke}${isolated}<circle cx="${lastX}" cy="${lastY}" r="2.5" fill="currentColor"></circle></svg>`;
  }

  function computeDailySeries(data, target, excludeCache, claudeOnly) {
    const dayCount = (data.timeline && data.timeline.length) || 0;
    if (!dayCount) return [];
    const { modelTier } = utils();
    const selectedSet = new Set(target.models);
    const series = Object.entries(data.timeline_by_model || {}).map(([key, values]) => {
      const modelName = String((data.model_index && data.model_index[key] && data.model_index[key].model) || '');
      const tier = modelTier ? modelTier(modelName) : null;
      return { modelName, tier, values: Array.isArray(values) ? values : [] };
    }).filter(({ tier }) => (!claudeOnly || Boolean(tier)));

    const start = Math.max(dayCount - SPARK_POINTS, 0);
    if (excludeCache && series.some(({ values }) => (
      values.length < dayCount
      || values.slice(start, dayCount).some((day) => !Number.isInteger(day && day.cached_input))
    ))) {
      return [];
    }

    return Array.from({ length: dayCount - start }, (_, offset) => {
      const index = start + offset;
      let numerator = 0;
      let denominator = 0;
      for (const { modelName, tier, values } of series) {
        const tokens = shareTokens(values[index], excludeCache);
        denominator += tokens;
        const isMatch = target.preset === 'custom' ? selectedSet.has(modelName) : tier === 'haiku';
        if (isMatch) numerator += tokens;
      }
      return denominator > 0 ? numerator / denominator : null;
    });
  }

  function syncModelChecklist(data, target) {
    const listEl = byId('allocation-model-list');
    if (!listEl) return;

    const tokenTotals = new Map();
    for (const row of (data && data.models) || []) {
      const name = String((row && row.model) || '').trim();
      if (!name) continue;
      tokenTotals.set(name, (tokenTotals.get(name) || 0) + num(row.total_tokens));
    }
    for (const savedName of target.models) {
      if (!tokenTotals.has(savedName)) tokenTotals.set(savedName, 0);
    }

    const sortedNames = Array.from(tokenTotals.entries())
      .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
      .map(([name]) => name);

    const selectedSet = new Set(target.models);
    const nodes = sortedNames.map((name) => {
      const label = document.createElement('label');
      label.className = 'allocation-model-option';
      const checkbox = document.createElement('input');
      checkbox.type = 'checkbox';
      checkbox.value = name;
      checkbox.checked = selectedSet.has(name);
      const span = document.createElement('span');
      span.textContent = name;
      label.appendChild(checkbox);
      label.appendChild(span);
      return label;
    });

    if (typeof listEl.replaceChildren === 'function') {
      listEl.replaceChildren(...nodes);
    } else {
      listEl.innerHTML = '';
      nodes.forEach((n) => listEl.appendChild(n));
    }
  }

  function syncFormInputs(target) {
    const minInput = byId('allocation-min-input');
    const maxInput = byId('allocation-max-input');
    if (minInput) minInput.value = String(target.minPct);
    if (maxInput) maxInput.value = String(target.maxPct);
    syncModelChecklist(lastPayload, target);
  }

  function showError(message) {
    const errEl = byId('allocation-target-error');
    if (!errEl) return;
    if (message) {
      errEl.textContent = message;
      errEl.hidden = false;
    } else {
      errEl.textContent = '';
      errEl.hidden = true;
    }
  }

  function setDisclosureOpen(open) {
    const toggle = byId('allocation-target-toggle');
    const panel = byId('allocation-target-panel');
    if (!toggle || !panel) return;
    panel.hidden = !open;
    toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (open) {
      showError('');
      syncFormInputs(getTarget());
    }
  }

  function render(data) {
    const payload = data && typeof data === 'object' ? data : {};
    lastPayload = payload;
    const target = getTarget();

    syncModelChecklist(payload, target);

    const valueEl = byId('readout-haiku');
    if (!valueEl) return;

    const labelEl = byId('card-haiku-label');
    if (labelEl) labelEl.textContent = targetLabel(target);

    const excludeCache = isExcludeCache();
    const claudeOnly = usesClaudeDenominator(target);
    const { modelTier, formatCompactNumber } = utils();
    const models = Array.isArray(payload.models) ? payload.models : [];
    const selectedSet = new Set(target.models);

    const tiers = { haiku: 0, sonnet: 0, opus: 0, claude: 0 };
    let numerator = 0;
    let denominator = 0;
    let rawDenominatorTokens = 0;

    for (const model of models) {
      const name = String((model && model.model) || '');
      const tier = modelTier ? modelTier(name) : null;
      if (claudeOnly && !tier) continue;
      const tokens = shareTokens(model, excludeCache);
      rawDenominatorTokens += num(model && model.total_tokens);
      denominator += tokens;
      if (target.preset === 'custom') {
        if (selectedSet.has(name)) numerator += tokens;
      } else if (tier) {
        tiers[tier] += tokens;
        if (tier === 'haiku') numerator += tokens;
      }
    }

    const row = typeof valueEl.closest === 'function' ? valueEl.closest('.readout__row') : byId('haiku-row');
    const sub = byId('card-haiku-subtext');
    const breakdown = byId('haiku-breakdown');
    const band = [target.minPct / 100, target.maxPct / 100];

    if (row && row.classList) row.classList.toggle('is-empty', denominator <= 0);

    if (denominator <= 0) {
      const hasUsage = (payload.summary && (payload.summary.call_count || payload.summary.total_tokens)) || models.length;
      valueEl.textContent = '–';
      if (sub) {
        if (!hasUsage) {
          sub.textContent = 'No data yet';
        } else if (excludeCache && rawDenominatorTokens > 0) {
          sub.textContent = claudeOnly
            ? 'No Claude tokens without cache reads in this view'
            : 'No tokens without cache reads in this view';
        } else {
          sub.textContent = claudeOnly ? 'No Claude tokens in this view' : 'No tokens in this view';
        }
      }
      if (row && typeof row.removeAttribute === 'function') row.removeAttribute('title');
      if (breakdown) breakdown.textContent = '';
    } else {
      const rounded = ((100 * numerator) / denominator).toFixed(1);
      const pctNum = Number(rounded);
      const status = pctNum < target.minPct ? 'below' : pctNum > target.maxPct ? 'above' : 'within';
      const minLabel = formatPctLabel(target.minPct);
      const maxLabel = formatPctLabel(target.maxPct);
      const basis = claudeOnly
        ? (excludeCache ? 'Of Claude tokens without cache reads' : 'Of all Claude tokens')
        : (excludeCache ? 'Of tokens without cache reads' : 'Of all tokens');

      let details;
      if (target.preset === 'custom') {
        const fmt = formatCompactNumber || String;
        const denomLabel = claudeOnly ? 'Claude tokens' : 'total tokens';
        details = `${fmt(numerator)} of ${fmt(denominator)} ${denomLabel}`;
      } else {
        const fmt = formatCompactNumber || String;
        const labels = { haiku: 'Haiku', sonnet: 'Sonnet', opus: 'Opus', claude: 'Other Claude' };
        details = Object.entries(tiers)
          .filter(([, tokens]) => tokens > 0)
          .map(([tier, tokens]) => `${labels[tier]} ${fmt(tokens)}`)
          .join(', ');
      }
      if (excludeCache) details += ' (without cache reads)';

      valueEl.textContent = `${rounded}%`;
      if (sub) sub.textContent = `${basis}, ${status} the ${minLabel}–${maxLabel}% target`;
      if (row && typeof row.setAttribute === 'function') row.setAttribute('title', details);
      if (breakdown) breakdown.textContent = details;
    }

    const daily = denominator > 0 ? computeDailySeries(payload, target, excludeCache, claudeOnly) : [];
    renderSparkline(byId('sparkline-haiku'), daily, band);
  }

  function applyForm() {
    const listEl = byId('allocation-model-list');
    const minInput = byId('allocation-min-input');
    const maxInput = byId('allocation-max-input');
    const selectedModels = listEl
      ? Array.from(listEl.querySelectorAll('input[type="checkbox"]:checked')).map((cb) => cb.value)
      : [];

    const validate = utils().validateAllocationTarget;
    const candidate = {
      preset: selectedModels.length > 0 ? 'custom' : 'haiku',
      models: selectedModels,
      minPct: minInput ? minInput.value : '',
      maxPct: maxInput ? maxInput.value : '',
    };
    const result = validate ? validate(candidate) : { valid: true, target: candidate };
    if (!result.valid) {
      showError(result.error || 'Invalid allocation target.');
      return false;
    }
    showError('');
    currentTarget = result.target;
    saveTarget(currentTarget);
    setDisclosureOpen(false);
    render(lastPayload);
    return true;
  }

  function resetTarget() {
    currentTarget = defaultTarget();
    saveTarget(currentTarget);
    showError('');
    syncFormInputs(currentTarget);
    render(lastPayload);
    return currentTarget;
  }

  function bindUi() {
    const toggle = byId('allocation-target-toggle');
    const panel = byId('allocation-target-panel');
    const form = byId('allocation-target-form');
    const resetBtn = byId('allocation-target-reset');
    const cancelBtn = byId('allocation-target-cancel');
    const basisGroup = byId('haiku-basis');

    if (toggle && panel) {
      toggle.addEventListener('click', () => {
        setDisclosureOpen(Boolean(panel.hidden));
      });
      panel.addEventListener('keydown', (event) => {
        if (event && event.key === 'Escape') {
          setDisclosureOpen(false);
          if (typeof toggle.focus === 'function') toggle.focus();
        }
      });
    }

    if (form) {
      form.addEventListener('submit', (event) => {
        if (event && typeof event.preventDefault === 'function') event.preventDefault();
        applyForm();
      });
    }

    if (resetBtn) {
      resetBtn.addEventListener('click', () => {
        resetTarget();
      });
    }

    if (cancelBtn) {
      cancelBtn.addEventListener('click', () => {
        showError('');
        syncFormInputs(getTarget());
        setDisclosureOpen(false);
        if (toggle && typeof toggle.focus === 'function') toggle.focus();
      });
    }

    if (basisGroup) {
      const syncBasis = () => render(lastPayload);
      basisGroup.addEventListener('click', syncBasis);
      basisGroup.addEventListener('keydown', (event) => {
        if (event && ['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) {
          syncBasis();
        }
      });
    }
  }

  function init() {
    if (initialized) return;
    initialized = true;
    currentTarget = loadTarget();
    syncFormInputs(currentTarget);
    bindUi();
  }

  init();

  window.DashboardAllocationTargets = {
    STORAGE_KEY,
    getTarget,
    resetTarget,
    applyForm,
    render,
    init,
  };
})();
