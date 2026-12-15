(function () {
  'use strict';

  const toggle = document.getElementById('routing-sim-toggle');
  const panel = document.getElementById('routing-sim-panel');
  const status = document.getElementById('routing-sim-status');
  const error = document.getElementById('routing-sim-error');
  const insights = document.getElementById('panel-insights');
  if (!toggle || !panel || !status || !error) return;

  let scope = null;
  let insightsOpen = insights ? !insights.hidden : true;
  let loading = false;

  function clearMessages() {
    status.textContent = '';
    status.hidden = true;
    error.innerHTML = '';
    error.hidden = true;
  }

  function load() {
    if (loading) return;
    loading = true;
    clearMessages();
    status.textContent = 'Loading simulator…';
    status.hidden = false;
    const script = document.createElement('script');
    script.src = '/static/js/routing-simulator.js';
    script.async = true;
    script.onload = () => {
      loading = false;
      const simulator = window.DashboardRoutingSimulator;
      if (!simulator || simulator === stub) {
        script.onerror();
        return;
      }
      toggle.removeEventListener('click', onToggle);
      panel.removeEventListener('keydown', onKeydown);
      error.removeEventListener('click', onRetry);
      clearMessages();
      simulator.setInsightsOpen(insightsOpen);
      if (scope) simulator.setScope(scope);
      simulator.setExpanded(!panel.hidden);
    };
    script.onerror = () => {
      loading = false;
      script.remove();
      clearMessages();
      if (!panel.hidden) {
        error.innerHTML = '<span class="chip">Error</span><span>Couldn\'t load routing simulator.</span> <button type="button" class="control" data-action="retry-loader" style="margin-left: auto;">Retry</button>';
        error.hidden = false;
      }
    };
    (document.head || document.body || document.documentElement).appendChild(script);
  }

  function setExpanded(open) {
    panel.hidden = !open;
    toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (open) load();
    else clearMessages();
  }

  function onToggle() {
    setExpanded(panel.hidden);
  }

  function onKeydown(event) {
    if (event.key === 'Escape') {
      setExpanded(false);
      toggle.focus();
    }
  }

  function onRetry(event) {
    const target = event.target;
    const button = (target && typeof target.closest === 'function'
      ? target.closest('[data-action="retry-loader"]') : null) || target;
    if (button && button.dataset && button.dataset.action === 'retry-loader') load();
  }

  const stub = {
    setScope(request) { scope = request; },
    setInsightsOpen(open) { insightsOpen = Boolean(open); },
    abortPending() { scope = null; },
    setExpanded,
  };
  window.DashboardRoutingSimulator = stub;
  toggle.addEventListener('click', onToggle);
  panel.addEventListener('keydown', onKeydown);
  error.addEventListener('click', onRetry);
})();
