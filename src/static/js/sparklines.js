/** Lightweight landing readouts, available before chart libraries load. */
(function () {
  'use strict';
  const SPARK_POINTS = 30;
  const num = value => Number.isFinite(Number(value)) ? Number(value) : 0;
  const SPARK_WIDTH = 96;
  const SPARK_HEIGHT = 28;

  function renderSparkline(mount, values, token, { max, band, gaps = false } = {}) {
    if (!mount) return;
    const series = values.slice(-SPARK_POINTS).map((value) => gaps && value === null ? null : num(value));
    const scale = max ?? series.reduce((m, v) => Math.max(m, v), 0);
    if (!series.some((value) => value !== null) || scale <= 0) {
      mount.innerHTML = '';
      return;
    }
    const padX = 3;
    const padTop = 3.5;
    const padBottom = 3.5;
    const plotHeight = SPARK_HEIGHT - padTop - padBottom;
    const step = series.length > 1 ? (SPARK_WIDTH - padX * 2) / (series.length - 1) : 0;
    const y = (value) => padTop + plotHeight - (value / scale) * plotHeight;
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
    const lines = segments.filter((points) => points.length > 1).map((points) => points.join(' '));
    const area = !series.includes(null) && lines.length
      ? `<path d="M${segments[0][0][0]},${SPARK_HEIGHT} L${lines[0].replace(/ /g, ' L')} L${lastX},${SPARK_HEIGHT} Z" fill="currentColor" fill-opacity="0.1" stroke="none"></path>`
      : '';
    const target = band
      ? `<rect class="spark-band" y="${y(band[1]).toFixed(2)}" width="${SPARK_WIDTH}" height="${(y(band[0]) - y(band[1])).toFixed(2)}"></rect>`
      : '';
    const stroke = lines.map((line) => `<polyline points="${line}" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"></polyline>`).join('');
    const isolated = segments.slice(0, -1).filter((points) => points.length === 1)
      .map(([[x, y]]) => `<circle cx="${x}" cy="${y}" r="0.75" fill="currentColor"></circle>`).join('');
    mount.innerHTML = `<svg class="spark-svg spark-svg--${token}" width="${SPARK_WIDTH}" height="${SPARK_HEIGHT}" viewBox="0 0 ${SPARK_WIDTH} ${SPARK_HEIGHT}" aria-hidden="true" focusable="false">${target}${area}${stroke}${isolated}<circle cx="${lastX}" cy="${lastY}" r="2.5" fill="currentColor"></circle></svg>`;
  }

  function update(data) {
    const days = (Array.isArray(data.timeline) ? data.timeline : [])
      .filter(row => row && row.date)
      .slice().sort((a, b) => String(a.date).localeCompare(String(b.date)));
    for (const [name, field, token] of [
      ['burn', 'cost_cached_usd', 'money'], ['tokens', 'total_tokens', 'tokens'],
      ['calls', 'call_count', 'count'],
    ]) {
      renderSparkline(document.getElementById('sparkline-' + name), days.map(day => day[field]), token);
    }
    window.DashboardAllocationTargets?.render(data);
  }
  window.DashboardSparklines = { update, renderSparkline };
})();
