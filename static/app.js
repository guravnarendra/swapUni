'use strict';

/* BSC Arb Finder — scanner only, no trading.
   Polls: GET /api/status, /api/opportunities, /api/logs
   Actions: POST /api/scan/start, /api/scan/stop, /api/config
   Reads:  GET /api/config, /api/pairs, /health
*/

var state = {
  opportunities: [],
  best: null,
  scannedAt: null,
  mode: 'demo',
  scanIntervalSec: 10,
  running: false,
  sortKey: 'net_profit_usd',
  sortDir: -1, // -1 = desc, 1 = asc
  pollTimer: null,
  apiDown: false
};

var filters = {
  minProfit: null,
  minSpread: null,
  pairQuery: '',
  dex: 'all'
};

/* ---------- helpers ---------- */

function $(id) { return document.getElementById(id); }

function escHtml(value) {
  return String(value == null ? '' : value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function fmtUsd(value) {
  if (value == null || isNaN(Number(value))) return '—';
  return '$' + Number(value).toFixed(2);
}

function fmtPrice(value) {
  if (value == null || isNaN(Number(value))) return '—';
  var n = Number(value);
  if (n === 0) return '0.0000';
  if (Math.abs(n) < 0.01) return n.toFixed(6);
  if (Math.abs(n) < 1) return n.toFixed(4);
  return n.toFixed(4);
}

function fmtPct(value) {
  if (value == null || isNaN(Number(value))) return '—';
  return Number(value).toFixed(2) + '%';
}

function fmtTime(value) {
  if (!value) return '—';
  var d = new Date(value);
  if (isNaN(d.getTime())) return String(value);
  return d.toLocaleString();
}

function showToast(message, isError) {
  var toast = $('toast');
  toast.textContent = message;
  toast.className = 'toast visible ' + (isError ? 'error' : 'success');
  window.clearTimeout(showToast._t);
  showToast._t = window.setTimeout(function () {
    toast.className = 'toast';
  }, 3500);
}

function showErrorBanner(message) {
  var banner = $('error-banner');
  banner.textContent = message;
  banner.classList.add('visible');
  state.apiDown = true;
}

function hideErrorBanner() {
  $('error-banner').classList.remove('visible');
  state.apiDown = false;
}

async function fetchJson(url, options) {
  var res = await fetch(url, options || {});
  if (!res.ok) {
    var text = '';
    try { text = await res.text(); } catch (e) { /* ignore */ }
    throw new Error('Request failed (' + res.status + '): ' + (text || res.statusText));
  }
  return res.json();
}

/* ---------- status ---------- */

function renderStatus(data) {
  state.running = !!data.running;
  state.mode = data.mode || 'demo';
  if (data.scan_interval_sec) state.scanIntervalSec = Number(data.scan_interval_sec);

  var modeBadge = $('mode-badge');
  var modeText = state.mode.toUpperCase();
  modeBadge.textContent = modeText;
  modeBadge.className = 'mode-badge ' + (state.mode === 'live' ? 'live' : 'demo');

  var runningEl = $('status-running');
  runningEl.textContent = state.running ? 'Running' : 'Stopped';
  runningEl.className = 'pill ' + (state.running ? 'running' : 'stopped');

  var rpcEl = $('status-rpc');
  var rpc = String(data.rpc_status || 'demo').toLowerCase();
  rpcEl.textContent = data.rpc_status || '—';
  rpcEl.className = 'pill ' + (rpc === 'ok' ? 'ok' : rpc === 'degraded' || rpc === 'demo' ? 'degraded' : 'error');

  $('status-block').textContent = data.block_number != null ? String(data.block_number) : '—';
  $('status-latency').textContent = data.latency_ms != null ? Number(data.latency_ms).toFixed(0) + ' ms' : '—';
  $('status-last-scan').textContent = fmtTime(data.last_scan_at);
  $('status-scan-count').textContent = String(data.scan_count || 0);
  $('status-opps-found').textContent = String(data.opportunities_found || 0);
  $('status-pairs-scanned').textContent = String(data.pairs_scanned || 0);

  $('btn-start').disabled = state.running;
  $('btn-stop').disabled = !state.running;
  $('refresh-note').textContent = 'Auto-refresh: every ' + state.scanIntervalSec + 's';
}

async function loadStatus() {
  var data = await fetchJson('/api/status');
  renderStatus(data);
  return data;
}

/* ---------- opportunities ---------- */

function applyFiltersAndSort(list) {
  var out = list.filter(function (o) {
    if (filters.minProfit != null && Number(o.net_profit_usd) < filters.minProfit) return false;
    if (filters.minSpread != null && Number(o.spread_pct) < filters.minSpread) return false;
    if (filters.pairQuery) {
      var hay = ((o.pair || '') + ' ' + (o.base || '') + ' ' + (o.quote || '')).toLowerCase();
      if (hay.indexOf(filters.pairQuery.toLowerCase()) === -1) return false;
    }
    if (filters.dex !== 'all' && o.buy_dex !== filters.dex) return false;
    return true;
  });
  var key = state.sortKey;
  out.sort(function (a, b) {
    var av = Number(a[key]);
    var bv = Number(b[key]);
    if (isNaN(av)) av = -Infinity;
    if (isNaN(bv)) bv = -Infinity;
    return (av - bv) * state.sortDir;
  });
  return out;
}

function renderBest() {
  var card = $('best-card');
  var content = $('best-content');
  var best = state.best;
  if (!best) {
    card.classList.add('none');
    content.innerHTML = '<p class="empty-state">No profitable opportunity above threshold right now.</p>';
    return;
  }
  card.classList.remove('none');
  var net = Number(best.net_profit_usd);
  content.innerHTML =
    '<div class="best-route">' + escHtml(best.pair || '—') +
    '<br>' + escHtml(best.buy_dex || '—') + '<span class="arrow">-&gt;</span>' + escHtml(best.sell_dex || '—') + '</div>' +
    '<div class="best-net' + (net < 0 ? ' negative' : '') + '">' + fmtUsd(net) + ' net profit</div>' +
    '<div class="best-grid">' +
    '<div><label>Spread</label><strong>' + fmtPct(best.spread_pct) + '</strong></div>' +
    '<div><label>Gross Profit</label><strong>' + fmtUsd(best.gross_profit_usd) + '</strong></div>' +
    '<div><label>Fees</label><strong>' + fmtUsd(best.fees_usd) + '</strong></div>' +
    '<div><label>Flash Loan Fee</label><strong>' + fmtUsd(best.flash_loan_fee_usd) + '</strong></div>' +
    '<div><label>Gas</label><strong>' + fmtUsd(best.gas_usd) + '</strong></div>' +
    '<div><label>Trade Size</label><strong>' + fmtUsd(best.trade_size_usd) + '</strong></div>' +
    '<div><label>Buy Price</label><strong>' + fmtPrice(best.buy_price) + '</strong></div>' +
    '<div><label>Sell Price</label><strong>' + fmtPrice(best.sell_price) + '</strong></div>' +
    '</div>';
}

function renderTable() {
  var body = $('opps-body');
  var rows = applyFiltersAndSort(state.opportunities);

  // Sort header indicators (default: Net Profit desc)
  var thNet = $('th-net');
  var thSpread = $('th-spread');
  thNet.textContent = 'Net Profit $ ' + (state.sortKey === 'net_profit_usd' ? (state.sortDir === -1 ? '↓' : '↑') : '↕');
  thSpread.textContent = 'Spread % ' + (state.sortKey === 'spread_pct' ? (state.sortDir === -1 ? '↓' : '↑') : '↕');

  if (!rows.length) {
    body.innerHTML = '<tr><td colspan="10" class="empty-state">' +
      (state.opportunities.length ? 'No opportunities match the current filters.' : 'No opportunities found yet.') +
      '</td></tr>';
  } else {
    body.innerHTML = rows.map(function (o) {
      var net = Number(o.net_profit_usd);
      var cls = net >= 5 ? ' class="highlight"' : '';
      var netCls = net >= 0 ? 'profit' : 'loss';
      return '<tr' + cls + '>' +
        '<td>' + escHtml(o.pair || '') + '</td>' +
        '<td>' + escHtml(o.buy_dex || '') + '</td>' +
        '<td>' + escHtml(o.sell_dex || '') + '</td>' +
        '<td>' + fmtPrice(o.buy_price) + '</td>' +
        '<td>' + fmtPrice(o.sell_price) + '</td>' +
        '<td>' + fmtPct(o.spread_pct) + '</td>' +
        '<td>' + fmtUsd(o.gross_profit_usd) + '</td>' +
        '<td>' + fmtUsd(o.fees_usd) + '</td>' +
        '<td class="' + netCls + '">' + fmtUsd(net) + '</td>' +
        '<td>' + fmtUsd(o.trade_size_usd) + '</td>' +
        '</tr>';
    }).join('');
  }
  $('opps-count').textContent = rows.length + ' shown / ' + state.opportunities.length + ' total' +
    (state.scannedAt ? ' · scanned at ' + fmtTime(state.scannedAt) : '');
}

async function loadOpportunities() {
  var data = await fetchJson('/api/opportunities');
  state.opportunities = Array.isArray(data.opportunities) ? data.opportunities : [];
  state.best = data.best || null;
  state.scannedAt = data.scanned_at || null;
  if (data.mode) {
    state.mode = data.mode;
    var modeBadge = $('mode-badge');
    modeBadge.textContent = data.mode.toUpperCase();
    modeBadge.className = 'mode-badge ' + (data.mode === 'live' ? 'live' : 'demo');
  }
  renderBest();
  renderTable();
}

/* ---------- logs ---------- */

function renderLogs(logs) {
  var list = $('logs-list');
  if (!logs || !logs.length) {
    list.innerHTML = '<p class="empty-state">No logs yet.</p>';
    return;
  }
  // Newest at top: backend may return oldest-first, so reverse a copy.
  var sorted = logs.slice().reverse();
  list.innerHTML = sorted.map(function (entry) {
    var level = String(entry.level || 'info').toLowerCase();
    return '<div class="log-line level-' + escHtml(level) + '">' +
      '<span class="log-time">' + escHtml(entry.time || '') + '</span>' +
      '<span>' + escHtml(entry.message || '') + '</span></div>';
  }).join('');
}

async function loadLogs() {
  var data = await fetchJson('/api/logs');
  renderLogs(Array.isArray(data.logs) ? data.logs : []);
}

/* ---------- config / settings ---------- */

function renderEnvStatus(config) {
  // Booleans only — never display values.
  function setBool(id, isSet) {
    var el = $(id);
    el.textContent = isSet ? 'Set' : 'Not set';
    el.className = isSet ? 'set' : 'not-set';
  }
  setBool('env-bsc-rpc-url', !!config.bsc_rpc_url_set);
  setBool('env-scan-interval', config.scan_interval_sec != null);
  setBool('env-trade-size', config.trade_size_usd != null);
  setBool('env-min-profit', config.min_profit_usd != null);
  setBool('env-min-spread', config.min_spread_pct != null);
}

async function loadConfig() {
  var data = await fetchJson('/api/config');
  renderEnvStatus(data);
  // Prefill settings + filters from backend config (RPC URL input stays blank:
  // its value is never displayed back).
  if (data.trade_size_usd != null) $('setting-trade-size').value = data.trade_size_usd;
  if (data.scan_interval_sec != null) $('setting-scan-interval').value = data.scan_interval_sec;
  if (data.min_profit_usd != null) {
    $('setting-min-profit').value = data.min_profit_usd;
    if ($('filter-min-profit').value === '') $('filter-min-profit').value = data.min_profit_usd;
  }
  if (data.min_spread_pct != null) {
    $('setting-min-spread').value = data.min_spread_pct;
    if ($('filter-min-spread').value === '') $('filter-min-spread').value = data.min_spread_pct;
  }
  if (data.scan_interval_sec) state.scanIntervalSec = Number(data.scan_interval_sec);
  return data;
}

async function postConfig(payload) {
  var data = await fetchJson('/api/config', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload)
  });
  renderEnvStatus(data);
  if (data.scan_interval_sec) {
    state.scanIntervalSec = Number(data.scan_interval_sec);
    schedulePolling();
  }
  return data;
}

/* ---------- polling ---------- */

async function refreshAll() {
  try {
    await loadStatus();
    await loadOpportunities();
    await loadLogs();
    hideErrorBanner();
  } catch (err) {
    showErrorBanner('API unreachable — retrying automatically. (' + err.message + ')');
  }
}

function schedulePolling() {
  if (state.pollTimer) window.clearInterval(state.pollTimer);
  var ms = Math.min(Math.max(state.scanIntervalSec, 5), 60) * 1000;
  state.pollTimer = window.setInterval(refreshAll, ms);
  $('refresh-note').textContent = 'Auto-refresh: every ' + state.scanIntervalSec + 's';
}

/* ---------- actions ---------- */

async function startScan() {
  try {
    await fetchJson('/api/scan/start', { method: 'POST' });
    showToast('Scanner started.');
    await refreshAll();
  } catch (err) {
    showToast('Could not start scanner: ' + err.message, true);
  }
}

async function stopScan() {
  try {
    await fetchJson('/api/scan/stop', { method: 'POST' });
    showToast('Scanner stopped.');
    await refreshAll();
  } catch (err) {
    showToast('Could not stop scanner: ' + err.message, true);
  }
}

function readFilterInputs() {
  var minProfit = $('filter-min-profit').value;
  var minSpread = $('filter-min-spread').value;
  filters.minProfit = minProfit === '' ? null : Number(minProfit);
  filters.minSpread = minSpread === '' ? null : Number(minSpread);
  filters.pairQuery = $('filter-pair').value.trim();
  filters.dex = $('filter-dex').value;
}

async function applyFilters() {
  readFilterInputs();
  renderTable();
  // Also push thresholds to the backend so it filters too.
  var payload = {};
  if (filters.minProfit != null && !isNaN(filters.minProfit)) payload.min_profit_usd = filters.minProfit;
  if (filters.minSpread != null && !isNaN(filters.minSpread)) payload.min_spread_pct = filters.minSpread;
  if (!Object.keys(payload).length) return;
  try {
    await postConfig(payload);
    showToast('Filters applied (client + backend).');
    await loadOpportunities();
  } catch (err) {
    showToast('Filters applied locally, but backend update failed: ' + err.message, true);
  }
}

function clearFilters() {
  $('filter-min-profit').value = '';
  $('filter-min-spread').value = '';
  $('filter-pair').value = '';
  $('filter-dex').value = 'all';
  readFilterInputs();
  renderTable();
}

async function saveSettings() {
  var rpcUrl = $('setting-rpc-url').value.trim();
  var tradeSize = Number($('setting-trade-size').value);
  var interval = Number($('setting-scan-interval').value);
  var minProfit = Number($('setting-min-profit').value);
  var minSpread = Number($('setting-min-spread').value);

  if ($('setting-scan-interval').value !== '' && (isNaN(interval) || interval < 5 || interval > 60)) {
    showToast('Scan interval must be between 5 and 60 seconds.', true);
    return;
  }

  var payload = {};
  if (rpcUrl) payload.bsc_rpc_url = rpcUrl; // omitted when blank = keep default; never echoed back
  if (!isNaN(tradeSize)) payload.trade_size_usd = tradeSize;
  if (!isNaN(interval)) payload.scan_interval_sec = interval;
  if (!isNaN(minProfit)) payload.min_profit_usd = minProfit;
  if (!isNaN(minSpread)) payload.min_spread_pct = minSpread;

  try {
    await postConfig(payload);
    $('setting-rpc-url').value = ''; // never keep/display the RPC URL value
    showToast('Settings saved.');
    await refreshAll();
  } catch (err) {
    showToast('Could not save settings: ' + err.message, true);
  }
}

function toggleSort(key) {
  if (state.sortKey === key) {
    state.sortDir = state.sortDir === -1 ? 1 : -1;
  } else {
    state.sortKey = key;
    state.sortDir = -1; // default desc for a newly chosen column
  }
  renderTable();
}

/* ---------- wiring (no inline handlers) ---------- */

document.addEventListener('DOMContentLoaded', function () {
  $('btn-start').addEventListener('click', startScan);
  $('btn-stop').addEventListener('click', stopScan);
  $('btn-refresh').addEventListener('click', refreshAll);
  $('btn-apply-filters').addEventListener('click', applyFilters);
  $('btn-clear-filters').addEventListener('click', clearFilters);
  $('btn-save-settings').addEventListener('click', saveSettings);
  $('th-net').addEventListener('click', function () { toggleSort('net_profit_usd'); });
  $('th-spread').addEventListener('click', function () { toggleSort('spread_pct'); });

  // Live client-side filtering as the user types/selects (backend push on Apply).
  $('filter-pair').addEventListener('input', function () { readFilterInputs(); renderTable(); });
  $('filter-dex').addEventListener('change', function () { readFilterInputs(); renderTable(); });
  $('filter-min-profit').addEventListener('input', function () { readFilterInputs(); renderTable(); });
  $('filter-min-spread').addEventListener('input', function () { readFilterInputs(); renderTable(); });

  // Initial load: config first (sets poll interval), then status/opps/logs.
  // /api/pairs is fetched for validation; its data is not rendered (table comes from /api/opportunities).
  loadConfig()
    .catch(function () { /* config failure is surfaced by refreshAll below */ })
    .finally(function () {
      fetchJson('/api/pairs').catch(function () { /* non-fatal */ });
      refreshAll();
      schedulePolling();
    });
});
