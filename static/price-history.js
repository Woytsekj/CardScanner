// Shared subtype-aware price-history dialog behavior for Inventory and Vending.
let historyContext = null;
let historyDays = 90;
let historyRequest = 0;
let historyController = null;
let inlineHistoryController = null;
let historySeries = [];
let inlineHistorySeries = [];
let inlineHistoryRequest = 0;

const historyDialog = document.getElementById('priceHistoryDialog');
const historyChart = document.getElementById('priceHistoryChart');
const historyStatus = document.getElementById('priceHistoryStatus');
const historyStats = document.getElementById('priceHistoryStats');
const historyTitle = document.getElementById('priceHistoryTitle');
const historySubtitle = document.getElementById('priceHistorySubtitle');
const historyMetric = document.getElementById('priceHistoryMetric');
const historyLegend = document.getElementById('priceHistoryLegend');

const PRICE_METRICS = ['market', 'low', 'mid', 'high', 'direct_low'];
const SERIES_COLORS = ['#35b7e6', '#f3c842', '#a78bfa', '#34d399', '#fb923c', '#f472b6', '#94a3b8', '#e879f9'];

function closePriceHistory() { if (historyDialog?.open) historyDialog.close(); }
function escHtml(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({
    '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'
  }[c]));
}
function localLabel(iso) {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleDateString(undefined, {month:'short', day:'numeric'});
}
function formatMoney(v) {
  return v == null || Number.isNaN(Number(v)) ? '—' : '$' + Number(v).toFixed(2);
}
function metricLabel(metric) {
  return ({market:'Market', low:'Low', mid:'Mid', high:'High', direct_low:'Direct low'})[metric] || 'Market';
}

const expandedHistoryDialog = document.getElementById('cardDetailHistoryExpanded');
const expandedHistoryTitle = document.getElementById('cardDetailHistoryExpandedTitle');
const expandedHistoryStatus = document.getElementById('cardDetailExpandedHistoryStatus');
const expandedHistoryStats = document.getElementById('cardDetailExpandedHistoryStats');
const expandedHistoryChart = document.getElementById('cardDetailExpandedPriceHistoryChart');
const expandedHistoryLegend = document.getElementById('cardDetailExpandedHistoryLegend');
const expandedHistoryMetric = document.getElementById('cardDetailExpandedHistoryMetric');

function appendSvg(target, tag, attributes, text) {
  const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
  Object.entries(attributes || {}).forEach(([key, value]) => node.setAttribute(key, value));
  if (text != null) node.textContent = text;
  target.appendChild(node);
  return node;
}

// Draw gently smoothed monotone cubic paths. Missing observations split runs,
// and Fritsch-Carlson tangent limiting avoids artificial overshoot.
function seriesPath(points, metric, xFn, yFn) {
  let path = '';
  let run = [];

  const flushRun = () => {
    if (!run.length) return;
    const coords = run.map(point => ({
      x: xFn(point.index),
      y: yFn(point.value)
    }));
    path += `M ${coords[0].x.toFixed(2)} ${coords[0].y.toFixed(2)} `;
    if (coords.length === 1) {
      run = [];
      return;
    }

    const secants = [];
    for (let i = 0; i < coords.length - 1; i++) {
      const dx = coords[i + 1].x - coords[i].x;
      secants.push(dx ? (coords[i + 1].y - coords[i].y) / dx : 0);
    }

    const tangents = new Array(coords.length);
    tangents[0] = secants[0];
    tangents[coords.length - 1] = secants[secants.length - 1];
    for (let i = 1; i < coords.length - 1; i++) {
      const before = secants[i - 1], after = secants[i];
      tangents[i] = before === 0 || after === 0 || Math.sign(before) !== Math.sign(after)
        ? 0 : (2 * before * after) / (before + after);
    }

    for (let i = 0; i < coords.length - 1; i++) {
      const start = coords[i], end = coords[i + 1];
      const dx = end.x - start.x;
      const slope = secants[i];
      if (!dx || !slope) {
        path += `L ${end.x.toFixed(2)} ${end.y.toFixed(2)} `;
        continue;
      }
      let alpha = tangents[i] / slope;
      let beta = tangents[i + 1] / slope;
      const magnitude = alpha * alpha + beta * beta;
      if (magnitude > 9) {
        const scale = 3 / Math.sqrt(magnitude);
        alpha *= scale;
        beta *= scale;
      }
      const firstX = start.x + dx / 3;
      const firstY = start.y + alpha * slope * dx / 3;
      const secondX = end.x - dx / 3;
      const secondY = end.y - beta * slope * dx / 3;
      path += `C ${firstX.toFixed(2)} ${firstY.toFixed(2)} ${secondX.toFixed(2)} ${secondY.toFixed(2)} ${end.x.toFixed(2)} ${end.y.toFixed(2)} `;
    }
    run = [];
  };

  points.forEach((point, index) => {
    const value = point[metric];
    if (!point.available || value == null || !Number.isFinite(Number(value))) {
      flushRun();
      return;
    }
    run.push({index, value: Number(value)});
  });
  flushRun();
  return path.trim();
}


function attachHistoryChartInteraction(targetChart, series, metric, labels, layout) {
  const {W, right, left, top, plotW, plotH, xFn} = layout;
  const count = labels.length;
  if (!count || !series.length) return;

  const tooltipWidth = Math.min(248, plotW - 16);
  const tooltipHeight = 42 + series.length * 20;
  const hitArea = appendSvg(targetChart, 'rect', {
    x: left, y: top, width: plotW, height: plotH,
    fill: 'transparent', stroke: 'transparent',
    'pointer-events': 'all', tabindex: '0', focusable: 'true',
    role: 'slider', 'aria-orientation': 'horizontal',
    'aria-label': 'Price history chart. Use the left and right arrow keys to inspect dates and prices.',
    'aria-valuemin': '1', 'aria-valuemax': String(count),
    'aria-valuenow': String(Math.max(1, Math.ceil(count / 2))),
    class: 'price-history-hit-area'
  });
  const hoverLayer = appendSvg(targetChart, 'g', {
    visibility: 'hidden', 'pointer-events': 'none', 'aria-hidden': 'true'
  });
  const crosshair = appendSvg(hoverLayer, 'line', {
    x1: left, x2: left, y1: top, y2: top + plotH,
    stroke: 'var(--muted)', 'stroke-width': '1',
    'stroke-dasharray': '4 4', opacity: '0.85'
  });
  const tooltip = appendSvg(hoverLayer, 'g', {});
  appendSvg(tooltip, 'rect', {
    x: 0, y: 0, width: tooltipWidth, height: tooltipHeight,
    rx: 6, fill: 'var(--panel)', stroke: 'var(--border)',
    'stroke-width': '1', opacity: '0.98'
  });
  const dateLabel = appendSvg(tooltip, 'text', {
    x: 10, y: 18, fill: 'var(--text)',
    'font-size': '12', 'font-weight': '700'
  }, '');
  const valueLabels = series.map((item, index) => appendSvg(tooltip, 'text', {
    x: 10, y: 39 + index * 20,
    fill: SERIES_COLORS[index % SERIES_COLORS.length],
    'font-size': '12', 'font-weight': '600'
  }, item.subtype_name));

  let currentIndex = Math.max(0, Math.floor((count - 1) / 2));

  function tooltipDetails(index) {
    const timestamp = labels[index]?.captured_at;
    const date = new Date(timestamp);
    const dateText = Number.isNaN(date.getTime())
      ? String(timestamp || 'Date unavailable')
      : date.toLocaleString(undefined, {
          year: 'numeric', month: 'short', day: 'numeric',
          hour: 'numeric', minute: '2-digit'
        });
    const values = series.map(item => {
      const point = item.points?.[index];
      const value = point?.available ? point[metric] : null;
      return item.subtype_name + ': ' + formatMoney(value);
    });
    return {dateText, values};
  }

  function showIndex(index) {
    currentIndex = Math.max(0, Math.min(count - 1, index));
    const x = xFn(currentIndex);
    const details = tooltipDetails(currentIndex);
    dateLabel.textContent = details.dateText;
    details.values.forEach((value, valueIndex) => {
      if (valueLabels[valueIndex]) valueLabels[valueIndex].textContent = value;
    });

    let tooltipX = x + 14;
    if (tooltipX + tooltipWidth > W - right - 4) tooltipX = x - tooltipWidth - 14;
    tooltipX = Math.max(left + 4, Math.min(tooltipX, W - right - tooltipWidth - 4));
    tooltip.setAttribute('transform', 'translate(' + tooltipX + ',' + (top + 10) + ')');
    crosshair.setAttribute('x1', String(x));
    crosshair.setAttribute('x2', String(x));
    hoverLayer.setAttribute('visibility', 'visible');

    hitArea.setAttribute('aria-valuenow', String(currentIndex + 1));
    hitArea.setAttribute(
      'aria-valuetext',
      details.dateText + '. ' + details.values.join('. ')
    );
  }

  function indexFromPointer(event) {
    const matrix = targetChart.getScreenCTM();
    if (!matrix) return currentIndex;
    try {
      const point = targetChart.createSVGPoint();
      point.x = event.clientX;
      point.y = event.clientY;
      const local = point.matrixTransform(matrix.inverse());
      const fraction = Math.max(0, Math.min(1, (local.x - left) / plotW));
      return Math.round(fraction * (count - 1));
    } catch (_) {
      return currentIndex;
    }
  }

  hitArea.addEventListener('pointermove', event => showIndex(indexFromPointer(event)));
  hitArea.addEventListener('pointerdown', event => showIndex(indexFromPointer(event)));
  hitArea.addEventListener('pointerleave', () => {
    hoverLayer.setAttribute('visibility', 'hidden');
  });
  hitArea.addEventListener('focus', () => showIndex(currentIndex));
  hitArea.addEventListener('blur', () => {
    hoverLayer.setAttribute('visibility', 'hidden');
  });
  hitArea.addEventListener('keydown', event => {
    let nextIndex = currentIndex;
    if (event.key === 'ArrowLeft' || event.key === 'ArrowDown') nextIndex -= 1;
    else if (event.key === 'ArrowRight' || event.key === 'ArrowUp') nextIndex += 1;
    else if (event.key === 'Home') nextIndex = 0;
    else if (event.key === 'End') nextIndex = count - 1;
    else return;
    event.preventDefault();
    showIndex(nextIndex);
  });
}

function renderHistoryChart(series, targetChart = historyChart, metric = 'market', targetLegend = historyLegend) {
  if (!targetChart) return;
  targetChart.innerHTML = '';
  if (targetLegend) targetLegend.innerHTML = '';
  const NS = 'http://www.w3.org/2000/svg';
  const W = 820, H = 360, left = 64, right = 18, top = 18, bottom = 48;
  const plotW = W-left-right, plotH = H-top-bottom;
  const labels = series[0]?.points || [];
  const values = series.flatMap(item => (item.points || [])
    .map(point => point[metric])
    .filter(value => value != null && Number.isFinite(Number(value)))
    .map(Number));
  if (!values.length) {
    appendSvg(targetChart, 'text', {
      x: W/2, y: H/2, 'text-anchor': 'middle', fill: '#888', 'font-size': '16'
    }, 'No price history for this metric');
    return;
  }

  let min = Math.min(...values), max = Math.max(...values);
  if (min === max) { min = Math.max(0, min - 1); max += 1; }
  const pad = (max-min)*0.08;
  min = Math.max(0, min-pad);
  max += pad;
  const count = labels.length;
  const xFn = index => left + (count <= 1 ? plotW/2 : (index/(count-1))*plotW);
  const yFn = value => top + (max-value)/(max-min)*plotH;

  for (let i=0;i<5;i++) {
    const value = min + (max-min)*(i/4);
    const y = yFn(value);
    appendSvg(targetChart, 'line', {
      x1:left, x2:W-right, y1:y, y2:y, stroke:'var(--border)', 'stroke-width':'1', opacity:'0.8'
    });
    appendSvg(targetChart, 'text', {
      x:left-8, y:y+4, 'text-anchor':'end', fill:'var(--muted)', 'font-size':'12'
    }, formatMoney(value));
  }

  const gridDates = [0, Math.floor((count-1)/2), Math.max(0,count-1)];
  [...new Set(gridDates)].forEach(index => {
    const x=xFn(index);
    appendSvg(targetChart, 'line', {
      x1:x, x2:x, y1:top, y2:H-bottom, stroke:'var(--border)', 'stroke-width':'1', opacity:'0.65'
    });
    appendSvg(targetChart, 'text', {
      x, y:H-17, 'text-anchor':'middle', fill:'var(--muted)', 'font-size':'12'
    }, labels[index] ? localLabel(labels[index].captured_at) : '');
  });

  series.forEach((item, index) => {
    const points = item.points || [];
    const color = SERIES_COLORS[index % SERIES_COLORS.length];
    const d = seriesPath(points, metric, xFn, yFn);
    if (d) {
      // A small marker with a native SVG title exposes the exact date and
      // price on hover/focus without adding a permanent tooltip over the line.
      let previousValue = null;
      points.forEach((point, pointIndex) => {
        const value = point[metric];
        if (!point.available || value == null || !Number.isFinite(Number(value))) {
          previousValue = null;
          return;
        }
        const numericValue = Number(value);
        const isLastPoint = pointIndex === points.length - 1;
        if (numericValue !== previousValue || isLastPoint) {
          const date = new Date(point.captured_at);
          const dateText = Number.isNaN(date.getTime()) ? String(point.captured_at || '') : date.toLocaleString();
          const pointTitle = `${item.subtype_name} · ${dateText} · ${metricLabel(metric)}: ${formatMoney(value)}`;
          const marker = appendSvg(targetChart, 'circle', {
            cx:xFn(pointIndex), cy:yFn(numericValue), r:'3.2', fill:color, opacity:'0.9'
          });
          appendSvg(marker, 'title', {}, pointTitle);
        }
        previousValue = numericValue;
      });
      appendSvg(targetChart, 'path', {
        d, fill:'none', stroke:color, 'stroke-width':'2.8',
        'stroke-linejoin':'round', 'stroke-linecap':'round'
      });
      const lastIndex = points.findLastIndex
        ? points.findLastIndex(point => point.available && point[metric] != null)
        : (() => {
            for (let i=points.length-1;i>=0;i--) {
              if (points[i].available && points[i][metric] != null) return i;
            }
            return -1;
          })();
      if (lastIndex >= 0) {
        appendSvg(targetChart, 'circle', {
          cx:xFn(lastIndex), cy:yFn(Number(points[lastIndex][metric])),
          r:'4', fill:color
        });
      }
    }
    if (targetLegend) {
      const label = document.createElement('span');
      label.className = 'price-history-legend-item';
      const swatch = document.createElement('i');
      swatch.style.backgroundColor = color;
      swatch.setAttribute('aria-hidden', 'true');
      label.appendChild(swatch);
      label.appendChild(document.createTextNode(item.subtype_name));
      targetLegend.appendChild(label);
    }
  });
  attachHistoryChartInteraction(targetChart, series, metric, labels, {
    W, left, right, top, plotW, plotH, xFn
  });
}

function renderHistoryStats(series, targetStats, metric) {
  if (!targetStats) return;
  const label = metricLabel(metric);
  const cards = [];
  series.forEach(item => {
    const points = item.points || [];
    const available = points.filter(point => point.available && point[metric] != null);
    if (!available.length) {
      cards.push(`<div><span>${escHtml(item.subtype_name)}</span><strong>Unavailable</strong><small>No ${escHtml(label.toLowerCase())} price</small></div>`);
      return;
    }
    const first = Number(available[0][metric]);
    const last = Number(available[available.length-1][metric]);
    const delta = last-first;
    const percent = first > 0 ? (delta/first)*100 : null;
    const sign = delta >= 0 ? '+' : '';
    const changeText = percent == null ? 'No percentage baseline' :
      `${sign}${formatMoney(delta)} (${sign}${percent.toFixed(1)}%)`;
    const latest = points[points.length-1];
    const stateNote = latest && !latest.available ? ' · no longer listed by provider' : '';
    cards.push(`<div><span>${escHtml(item.subtype_name)}</span><strong>${formatMoney(last)}</strong><small>${escHtml(changeText + stateNote)}</small></div>`);
  });
  targetStats.innerHTML = cards.join('');
}

function renderHistoryData(series, targetChart, targetStats, targetLegend, metric) {
  renderHistoryStats(series, targetStats, metric);
  renderHistoryChart(series, targetChart, metric, targetLegend);
}

function refreshExpandedCardHistory() {
  if (!expandedHistoryDialog?.open) return;
  const currentName = document.getElementById('oracleTitle')?.textContent || 'Selected card';
  const currentStatus = document.getElementById('cardDetailHistoryStatus');
  const inlineMetric = document.getElementById('cardDetailHistoryMetric');
  const activeRange = document.querySelector('.card-detail-history-range.active');
  if (expandedHistoryTitle) expandedHistoryTitle.textContent = currentName + ' · Price History';
  if (expandedHistoryStatus) expandedHistoryStatus.textContent = currentStatus?.textContent || '';
  if (expandedHistoryMetric && inlineMetric) expandedHistoryMetric.value = inlineMetric.value;
  document.querySelectorAll('.card-detail-expanded-range').forEach(button => {
    button.classList.toggle('active', Number(button.dataset.days) === Number(activeRange?.dataset.days || 90));
  });
  if (inlineHistorySeries.length && expandedHistoryChart) {
    renderHistoryData(
      inlineHistorySeries, expandedHistoryChart, expandedHistoryStats,
      expandedHistoryLegend, inlineMetric?.value || 'market'
    );
  } else {
    if (expandedHistoryChart) expandedHistoryChart.innerHTML = '';
    if (expandedHistoryStats) expandedHistoryStats.innerHTML = '';
    if (expandedHistoryLegend) expandedHistoryLegend.innerHTML = '';
  }
}

async function loadPriceHistory(days) {
  historyDays = days;
  if (!historyContext || !historyStatus) return;
  if (historyController) historyController.abort();
  historyController = new AbortController();
  const thisRequest = ++historyRequest;
  historyStatus.textContent = `Loading ${days}-day history…`;
  historySeries = [];
  historyStats.innerHTML = '';
  historyChart.innerHTML = '';
  if (historyLegend) historyLegend.innerHTML = '';
  try {
    const response = await fetch(`/api/price-history/${encodeURIComponent(historyContext.tcg)}?days=${days}`, {
      credentials: 'same-origin',
      cache: 'no-store',
      headers: {'Accept': 'application/json'},
      signal: historyController.signal
    });
    const data = await response.json().catch(() => ({}));
    if (thisRequest !== historyRequest) return;
    if (!response.ok || !data.success) {
      historyStatus.textContent = data.error || 'Could not load price history.';
      return;
    }
    historySeries = data.series || [];
    const dailyPoints = historySeries[0]?.points?.length || 0;
    historyStatus.textContent = dailyPoints
      ? `${dailyPoints} history points · ${historySeries.length} provider subtype(s) · timezone ${data.timezone}`
      : 'No historical observations have been recorded for this product yet.';
    if (historySeries.length) {
      renderHistoryData(historySeries, historyChart, historyStats, historyLegend, historyMetric?.value || 'market');
    }
  } catch (error) {
    if (thisRequest !== historyRequest || error?.name === 'AbortError') return;
    historyStatus.textContent = 'Could not load price history.';
  }
}

document.querySelectorAll('.price-history-button').forEach(button => {
  button.addEventListener('click', () => {
    historyContext = {tcg: button.dataset.tcg, name: button.dataset.name};
    historyTitle.textContent = `${historyContext.name} · Price History`;
    historySubtitle.textContent = `TCGplayer #${historyContext.tcg}`;
    document.querySelectorAll('.history-range').forEach(item =>
      item.classList.toggle('active', Number(item.dataset.days) === 90)
    );
    if (historyMetric) historyMetric.value = 'market';
    historyDialog.showModal();
    loadPriceHistory(90);
  });
});
document.querySelectorAll('.history-range').forEach(button => {
  button.addEventListener('click', () => {
    document.querySelectorAll('.history-range').forEach(item => item.classList.remove('active'));
    button.classList.add('active');
    loadPriceHistory(Number(button.dataset.days));
  });
});
historyMetric?.addEventListener('change', () => {
  if (historySeries.length) renderHistoryData(historySeries, historyChart, historyStats, historyLegend, historyMetric.value);
});

async function loadCardDetailHistory(tcg, days, requestId) {
  const status = document.getElementById('cardDetailHistoryStatus');
  const stats = document.getElementById('cardDetailHistoryStats');
  const chart = document.getElementById('cardDetailPriceHistoryChart');
  const legend = document.getElementById('cardDetailHistoryLegend');
  const metricSelect = document.getElementById('cardDetailHistoryMetric');
  if (!status || !stats || !chart) return;
  if (inlineHistoryController) inlineHistoryController.abort();
  inlineHistorySeries = [];
  inlineHistoryController = tcg ? new AbortController() : null;
  stats.innerHTML = '';
  chart.innerHTML = '';
  if (legend) legend.innerHTML = '';
  if (!tcg) {
    status.textContent = 'No TCGplayer product is linked to this printing, so price history is unavailable.';
    refreshExpandedCardHistory();
    return;
  }
  status.textContent = `Loading ${days}-day price history…`;
  refreshExpandedCardHistory();
  try {
    const response = await fetch(`/api/price-history/${encodeURIComponent(tcg)}?days=${days}`, {
      credentials: 'same-origin',
      cache: 'no-store',
      headers: {'Accept': 'application/json'},
      signal: inlineHistoryController?.signal
    });
    const data = await response.json().catch(() => ({}));
    if (requestId !== inlineHistoryRequest) return;
    if (!response.ok || !data.success) {
      status.textContent = data.error || 'Could not load price history.';
      refreshExpandedCardHistory();
      return;
    }
    inlineHistorySeries = data.series || [];
    const dailyPoints = inlineHistorySeries[0]?.points?.length || 0;
    status.textContent = dailyPoints
      ? `${dailyPoints} history points · ${inlineHistorySeries.length} provider subtype(s) · timezone ${data.timezone}`
      : 'No historical observations have been recorded for this product yet.';
    if (inlineHistorySeries.length) {
      renderHistoryData(
        inlineHistorySeries, chart, stats, legend,
        metricSelect?.value || 'market'
      );
    }
    refreshExpandedCardHistory();
  } catch (error) {
    if (requestId === inlineHistoryRequest && error?.name !== 'AbortError') {
      status.textContent = 'Could not load price history.';
      refreshExpandedCardHistory();
    }
  }
}

window.openCardDetailPriceHistory = function(tcg, name) {
  const requestId = ++inlineHistoryRequest;
  if (inlineHistoryController) inlineHistoryController.abort();
  inlineHistoryController = null;
  inlineHistorySeries = [];
  const status = document.getElementById('cardDetailHistoryStatus');
  const metricSelect = document.getElementById('cardDetailHistoryMetric');
  if (status) status.textContent = tcg
    ? 'Preparing price history…'
    : 'No TCGplayer product is linked to this printing, so price history is unavailable.';
  if (!tcg) {
    const stats = document.getElementById('cardDetailHistoryStats');
    const chart = document.getElementById('cardDetailPriceHistoryChart');
    const legend = document.getElementById('cardDetailHistoryLegend');
    if (stats) stats.innerHTML = '';
    if (chart) chart.innerHTML = '';
    if (legend) legend.innerHTML = '';
  }
  if (expandedHistoryDialog?.open) expandedHistoryDialog.close();
  document.querySelectorAll('.card-detail-history-range, .card-detail-expanded-range').forEach(button =>
    button.classList.toggle('active', Number(button.dataset.days) === 90)
  );
  if (metricSelect) metricSelect.value = 'market';
  if (expandedHistoryMetric) expandedHistoryMetric.value = 'market';
  if (tcg) void loadCardDetailHistory(tcg, 90, requestId);
};
function setCardDetailHistoryRange(days) {
  document.querySelectorAll('.card-detail-history-range, .card-detail-expanded-range').forEach(button =>
    button.classList.toggle('active', Number(button.dataset.days) === Number(days))
  );
  const link = document.getElementById('oracleTcgplayerLink');
  const tcg = link && !link.hidden ? link.href.split('/').pop() : '';
  void loadCardDetailHistory(tcg, Number(days), ++inlineHistoryRequest);
}
document.querySelectorAll('.card-detail-history-range, .card-detail-expanded-range').forEach(button =>
  button.addEventListener('click', () => setCardDetailHistoryRange(button.dataset.days))
);
function setCardDetailHistoryMetric(metric) {
  const inlineMetric = document.getElementById('cardDetailHistoryMetric');
  if (inlineMetric) inlineMetric.value = metric;
  if (expandedHistoryMetric) expandedHistoryMetric.value = metric;
  if (inlineHistorySeries.length) {
    renderHistoryData(
      inlineHistorySeries,
      document.getElementById('cardDetailPriceHistoryChart'),
      document.getElementById('cardDetailHistoryStats'),
      document.getElementById('cardDetailHistoryLegend'),
      metric
    );
  }
  refreshExpandedCardHistory();
}
document.getElementById('cardDetailHistoryMetric')?.addEventListener('change', event =>
  setCardDetailHistoryMetric(event.target.value)
);
expandedHistoryMetric?.addEventListener('change', event =>
  setCardDetailHistoryMetric(event.target.value)
);
document.getElementById('expandCardDetailHistory')?.addEventListener('click', () => {
  if (!expandedHistoryDialog || expandedHistoryDialog.open) return;
  expandedHistoryDialog.showModal();
  refreshExpandedCardHistory();
});
document.getElementById('closeCardDetailHistoryExpanded')?.addEventListener('click', () => {
  if (expandedHistoryDialog?.open) expandedHistoryDialog.close();
});
expandedHistoryDialog?.addEventListener('click', event => {
  if (event.target === expandedHistoryDialog) expandedHistoryDialog.close();
});
