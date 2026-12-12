/**
 * DashboardUtils - Shared pure helpers for the AI Usage dashboard.
 * No DOM state; safe to load before all other dashboard modules.
 */
(function () {
  'use strict';

  /**
   * Format numbers compactly (e.g. 1.5M, 20.4K)
   */
  function formatCompactNumber(num) {
    const n = Math.abs(Number(num));
    if (n >= 1e9) return (num / 1e9).toFixed(1) + 'B';
    if (n >= 1e6) return (num / 1e6).toFixed(1) + 'M';
    if (n >= 1e3) return (num / 1e3).toFixed(1) + 'K';
    return String(num);
  }

  /**
   * Format date strings cleanly
   */
  function formatDateTime(isoString, timeZone) {
    if (!isoString) return '—';
    try {
      const d = new Date(isoString);
      if (isNaN(d.getTime())) return String(isoString).slice(0, 19);
      if (timeZone) {
        const parts = new Intl.DateTimeFormat('en-CA', {
          timeZone: String(timeZone),
          year: 'numeric',
          month: '2-digit',
          day: '2-digit',
          hour: '2-digit',
          minute: '2-digit',
          second: '2-digit',
          hour12: false,
          hourCycle: 'h23',
        }).formatToParts(d);
        const values = Object.fromEntries(parts.map((part) => [part.type, part.value]));
        return `${values.year}-${values.month}-${values.day} ${values.hour}:${values.minute}:${values.second}`;
      }
      const pad = (n) => String(n).padStart(2, '0');
      return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
    } catch {
      return String(isoString).slice(0, 19);
    }
  }

  // Tool identity: one mapping used by every renderer. Display names are fixed.
  const TOOL_LABELS = {
    codex: 'Codex',
    claude: 'Claude Code',
    agy: 'Antigravity',
    other: 'Other',
  };
  const TOOL_ALIASES = {
    codex: 'codex',
    claude: 'claude',
    'claude-code': 'claude',
    claude_code: 'claude',
    anthropic: 'claude',
    agy: 'agy',
    antigravity: 'agy',
    gemini: 'agy',
    google: 'agy',
  };
  const HAIKU_TARGET = { min: 0.60, max: 0.70 };
  const ALLOCATION_TARGET_DEFAULT = Object.freeze({
    preset: 'haiku',
    models: Object.freeze([]),
    minPct: 60,
    maxPct: 70,
  });

  function cloneDefaultAllocationTarget() {
    return {
      preset: ALLOCATION_TARGET_DEFAULT.preset,
      models: [],
      minPct: ALLOCATION_TARGET_DEFAULT.minPct,
      maxPct: ALLOCATION_TARGET_DEFAULT.maxPct,
    };
  }

  /**
   * Validate a model allocation target configuration.
   * Returns { valid: true, target } or { valid: false, error }.
   */
  function validateAllocationTarget(raw) {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
      return { valid: false, error: 'Target configuration must be an object.' };
    }
    // Blank/whitespace input must be rejected before Number() turns it into 0.
    // Only finite numbers and non-blank numeric strings are accepted (null/boolean/array are not).
    const isMissing = (value) => !(
      (typeof value === 'number' && Number.isFinite(value))
      || (typeof value === 'string' && value.trim() !== '')
    );
    if (isMissing(raw.minPct) || isMissing(raw.maxPct)) {
      return { valid: false, error: 'Enter both minimum and maximum percentages.' };
    }
    const minPct = Number(raw.minPct);
    const maxPct = Number(raw.maxPct);
    if (!Number.isFinite(minPct) || !Number.isFinite(maxPct)) {
      return { valid: false, error: 'Min and max percentages must be valid numbers.' };
    }
    if (minPct < 0 || minPct > 100 || maxPct < 0 || maxPct > 100) {
      return { valid: false, error: 'Percentages must be between 0 and 100.' };
    }
    if (minPct > maxPct) {
      return { valid: false, error: 'Minimum percentage cannot exceed maximum percentage.' };
    }
    if (raw.models !== undefined && !Array.isArray(raw.models)) {
      return { valid: false, error: 'Selected models must be a list.' };
    }
    const seen = new Set();
    const models = [];
    for (const item of raw.models || []) {
      if (typeof item !== 'string') continue;
      const name = item.trim();
      if (!name || seen.has(name)) continue;
      seen.add(name);
      models.push(name);
    }
    const preset = models.length > 0 ? 'custom' : 'haiku';
    return {
      valid: true,
      target: {
        preset,
        models,
        minPct: Math.round(minPct * 10) / 10,
        maxPct: Math.round(maxPct * 10) / 10,
      },
    };
  }

  function normalizeAllocationTarget(raw) {
    const result = validateAllocationTarget(raw);
    return result.valid ? result.target : cloneDefaultAllocationTarget();
  }

  function toolKey(value) {
    if (value && typeof value === 'object') {
      const tool = String(value.tool || '').toLowerCase();
      value = tool && tool !== 'all' ? tool : value.provider;
    }
    return TOOL_ALIASES[String(value || '').toLowerCase().trim()] || 'other';
  }

  function isSharedModel(model) {
    return model?.tool === 'all' || model?.tools?.length > 1;
  }

  function modelToolShares(model) {
    if (!isSharedModel(model)) return [model];
    if (model.tools?.length) return model.tools;
    return [{
      tool: 'other',
      total_tokens: model.total_tokens ?? 0,
      cost_cached_usd: model.cost_cached_usd ?? model.est_cost_cached_usd ?? 0,
      call_count: model.call_count ?? 0,
    }];
  }

  function toolLabel(value) {
    return isSharedModel(value) ? 'Multiple tools' : TOOL_LABELS[toolKey(value)];
  }

  function splitToolLabel(tool) {
    const key = String(tool || '').trim().toLowerCase();
    if (!key || Object.hasOwn(TOOL_ALIASES, key)) return toolLabel(key);
    return key.split(/[-_\s]+/).filter(Boolean)
      .map((part) => part[0].toUpperCase() + part.slice(1)).join(' ') || toolLabel(key);
  }

  function formatToolTokenSplit(entries, formatTokens = formatInt) {
    return [...entries].filter(([, tokens]) => Number.isFinite(tokens) && tokens > 0)
      .sort((a, b) => b[1] - a[1])
      .map(([tool, tokens]) => `${splitToolLabel(tool)} ${formatTokens(tokens)}`).join(' · ');
  }

  function toolDotHtml(value) {
    const key = isSharedModel(value) ? 'other' : toolKey(value);
    return `<span class="dot dot--${key}" aria-hidden="true"></span>`;
  }

  function modelDisplayName(name) {
    return String(name || 'unknown');
  }

  function modelTier(name) {
    const normalized = String(name || '').trim().toLowerCase();
    return ['haiku', 'sonnet', 'opus'].find((tier) => normalized.includes(tier))
      || (normalized.startsWith('claude') ? 'claude' : null);
  }

  /**
   * Provider identity as [tool dot][tool name]; the name always accompanies the dot.
   */
  function providerBadge(tool) {
    const key = isSharedModel(tool) ? 'other' : toolKey(tool);
    const label = toolLabel(tool);
    return {
      key,
      label,
      className: 'provider',
      text: `${toolDotHtml(key)}<span>${label}</span>`,
    };
  }

  // AGY token counts come from the usage agy records in its conversation
  // databases; only sessions with no recorded counts fall back to an estimate
  // from transcript text, flagged `estimated`. Codex/Claude counts come from
  // recorded usage. The backend preserves token provenance with
  // `estimated` / `token_source`. Cost provenance stays in
  // `cost_source`/`pricing_status`.
  const EST_TOOLTIP = 'Estimated from transcript text because Antigravity recorded no token counts for this session. Other counts are the exact figures each tool recorded.';
  const PROVENANCE_LABELS = {
    reported: 'reported',
    estimated: 'est.',
    mixed: 'mixed',
  };
  function tokenProvenance(row) {
    if (!row || typeof row !== 'object') return 'reported';
    const source = String(row.token_source || (row.metadata && row.metadata.token_source) || '').toLowerCase();
    if (source === 'estimated' || source === 'mixed' || source === 'reported') return source;
    if (row.estimated === true || (row.metadata && row.metadata.estimated === true)) return 'estimated';
    if (Object.prototype.hasOwnProperty.call(row, 'estimated') || Object.prototype.hasOwnProperty.call(row, 'token_source')) {
      return 'reported';
    }
    const tool = String(row.tool || '').toLowerCase();
    return tool === 'antigravity' || tool === 'agy' || tool === 'google' ? 'estimated' : 'reported';
  }
  function isEstimatedRow(row) {
    return tokenProvenance(row) !== 'reported';
  }
  function provenanceLabel(row) {
    return PROVENANCE_LABELS[tokenProvenance(row)] || PROVENANCE_LABELS.reported;
  }

  /**
   * Compact number to three significant digits (2.62B, 26.2M, 262M, 842).
   */
  function formatCompactSig(num) {
    const n = Number(num);
    if (!Number.isFinite(n)) return '0';
    const abs = Math.abs(n);
    const units = [['', 1], ['K', 1e3], ['M', 1e6], ['B', 1e9], ['T', 1e12]];
    let idx = 0;
    while (idx < units.length - 1 && abs >= units[idx + 1][1]) idx += 1;
    let scaled = n / units[idx][1];
    if (Math.abs(Number(scaled.toPrecision(3))) >= 1000 && idx < units.length - 1) {
      idx += 1;
      scaled = n / units[idx][1];
    }
    if (idx === 0) return String(Math.round(n));
    const magnitude = Math.abs(scaled);
    const digits = magnitude >= 100 ? 0 : (magnitude >= 10 ? 1 : 2);
    return `${scaled.toFixed(digits)}${units[idx][0]}`;
  }

  /** US-formatted dollar amount, e.g. $2,663.05. */
  function formatUsd(value, decimals = 2) {
    const n = Number(value);
    const safe = Number.isFinite(n) ? n : 0;
    return `${safe < 0 ? '-' : ''}$${Math.abs(safe).toLocaleString('en-US', {
      minimumFractionDigits: decimals,
      maximumFractionDigits: decimals,
    })}`;
  }

  /** Dollars per 1M tokens: three decimals under $1, two otherwise. */
  function formatRate(value) {
    const n = Number(value);
    const safe = Number.isFinite(n) ? n : 0;
    return formatUsd(safe, Math.abs(safe) < 1 ? 3 : 2);
  }

  /** Integer with thousands separators. */
  function formatInt(value) {
    const n = Number(value);
    return (Number.isFinite(n) ? Math.round(n) : 0).toLocaleString('en-US');
  }

  /**
   * Helper to escape HTML and prevent XSS
   */
  function escapeHtml(str) {
    if (!str) return '';
    return String(str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#039;');
  }

  /**
   * Toast notification display.
   * Looks up the container on each call so this helper stays
   * independent of the orchestrator's cached element registry.
   */
  function showToast(message, type = 'info') {
    const container = document.getElementById('toast-container');
    if (!container) return;

    const toast = document.createElement('div');
    toast.className = 'toast';
    toast.innerHTML = `${type === 'error' ? '<span class="toast__dot" aria-hidden="true"></span>' : ''}<span>${escapeHtml(String(message))}</span>`;

    container.appendChild(toast);
    setTimeout(() => {
      toast.style.opacity = '0';
      setTimeout(() => toast.remove(), 130);
    }, 4000);
  }

  /** Capture age is recalculated by the renderer, without a ticking timer. */
  function relativeTime(isoString, now = Date.now()) {
    const timestamp = isoString ? Date.parse(isoString) : NaN;
    if (!Number.isFinite(timestamp)) return 'capture time unavailable';
    const minutes = Math.floor(Math.max(0, now - timestamp) / 60000);
    if (minutes < 1) return 'just now';
    if (minutes < 60) return `${minutes} min ago`;
    const hours = Math.floor(minutes / 60);
    if (hours < 24) return `${hours} h ago`;
    const days = Math.floor(hours / 24);
    return `${days} ${days === 1 ? 'day' : 'days'} ago`;
  }

  window.DashboardUtils = {
    formatCompactNumber,
    formatDateTime,
    relativeTime,
    providerBadge,
    toolKey,
    toolLabel,
    toolDotHtml,
    isSharedModel,
    modelToolShares,
    formatToolTokenSplit,
    modelDisplayName,
    modelTier,
    HAIKU_TARGET,
    ALLOCATION_TARGET_DEFAULT,
    validateAllocationTarget,
    normalizeAllocationTarget,
    formatCompactSig,
    formatUsd,
    formatRate,
    formatInt,
    escapeHtml,
    showToast,
    tokenProvenance,
    isEstimatedRow,
    provenanceLabel,
    EST_TOOLTIP,
  };
})();
