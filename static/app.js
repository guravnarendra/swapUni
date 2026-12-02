'use strict';

/* BSC Arb Finder — scanner only, no trading.
   Live data only: there is no fallback / fake-price mode. When the RPC is
   down the UI says so plainly and shows no opportunities (stale rows are
   cleared, never presented as current).
   Polls: GET /api/status, /api/opportunities, /api/logs
   Actions: POST /api/scan/start, /api/scan/stop, /api/config
   Reads:  GET /api/config, /api/pairs, /health
   Newer backend fields (rpc_endpoints, scans_ok/scans_failed,
   effective_scan_interval_sec, unreliable_pairs, last_error, bsc_rpc_urls)
   are rendered when present and tolerated when absent.
*/

var state = {
  opportunities: [],
  best: null,
  scannedAt: null,
  mode: 'unknown',
  rpcStatus: 'unknown',
  scanIntervalSec: 10,
  effectiveScanIntervalSec: null,
  running: false,
  sortKey: 'net_profit_usd',
  sortDir: -1, // -1 = desc, 1 = asc
  pollTimer: null,
  apiDown: false,
  rpcDown: false,
  lastError: null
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

/* First non-null/non-undefined candidate, else null. */
function firstPresent() {
  for (var i = 0; i < arguments.length; i++) {
    if (arguments[i] !== undefined && arguments[i] !== null) return arguments[i];
  }
  return null;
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

/* RPC-down banner: exact headline, escaped last_error, hint. Never a toast
   per poll — the banner text is updated in place. */
function showRpcDownBanner(lastError) {
  var banner = $('error-banner');
  var html = '<strong>Live RPC down — no data, no fake prices.</strong>';
  if (lastError) html += ' ' + escHtml(lastError);
  html += ' <span class="error-hint">Check BSC_RPC_URLS in Settings / environment and try again.</span>';
  banner.innerHTML = html;
  banner.classList.add('visible');
  state.apiDown = false;
}

function showApiBanner(message) {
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

/* ---------- RPC-down detection ---------- */

/* Down when the backend says so (mode "error", rpc_status "error"/"down"),
   or when it reports any mode other than "live" — only "live" means real
   prices, anything else is no-live-data and must never be shown as data.
   A missing mode field is tolerated (judged by rpc_status alone). */
function isRpcDown(mode, rpcStatus) {
  var m = String(mode || '').toLowerCase();
  var r = String(rpcStatus || '').toLowerCase();
  if (r === 'error' || r === 'down') return true;
  if (m && m !== 'live') return true;
  return false;
}

function renderModeBadge() {
  var badge = $('mode-badge');
  if (state.rpcDown) {
    badge.textContent = 'RPC DOWN';
    badge.className = 'mode-badge down';
  } else if (state.rpcStatus === 'ok' || state.rpcStatus === 'degraded') {
    badge.textContent = 'LIVE';
    badge.className = 'mode-badge live';
  } else {
    badge.textContent = '—';
    badge.className = 'mode-badge unknown';
  }
}

/* Drop any rows fetched before the outage — they are not current data. */
function clearStaleOpportunities() {
  state.opportunities = [];
  state.best = null;
  state.scannedAt = null;
  renderBest();
  renderTable();
}

/* ---------- RPC endpoints panel ---------- */

/* Hostname only — never echo a full RPC URL (or its path/query) into the page. */
function maskEndpointHost(ep, index) {
  var masked = ep.masked_host || ep.host || ep.hostname || ep.name;
  if (masked) return String(masked);
  var url = ep.url || ep.rpc_url || ep.endpoint;
  if (url) {
    try { return new URL(String(url)).hostname; } catch (e) { /* fall through */ }
    return 'endpoint ' + (index + 1);
  }
  return 'endpoint ' + (index + 1);
}

function endpointStatusInfo(raw) {
  var s = String(raw || 'unknown').toLowerCase();
  if (s === 'ok' || s === 'healthy' || s === 'up') return { label: 'ok', cls: 'ok' };
  if (s === 'cooling_down' || s === 'cooling' || s === 'backoff' ||
      s === 'backing_off' || s === 'rate_limited' || s === 'rate-limited') {
    return { label: 'cooling down', cls: 'degraded' };
  }
  if (s === 'down' || s === 'error' || s === 'failed') return { label: 'down', cls: 'error' };
  return { label: s, cls: 'unknown' };
}

function renderRpcPanel(data) {
  var body = $('rpc-endpoints-body');
  var note = $('rpc-note');
  var endpoints = Array.isArray(data.rpc_endpoints) ? data.rpc_endpoints : null;
  var cooling = false;

  if (endpoints && endpoints.length) {
    body.innerHTML = endpoints.map(function (ep, i) {
      var info = endpointStatusInfo(ep.status);
      if (info.cls === 'degraded') cooling = true;
      var failures = firstPresent(ep.failures, ep.failure_count, ep.fail_count);
      var err = firstPresent(ep.last_error, ep.error, ep.lastError);
      return '<tr>' +
        '<td>' + escHtml(maskEndpointHost(ep, i)) + '</td>' +
        '<td><span class="pill ' + info.cls + '">' + escHtml(info.label) + '</span></td>' +
        '<td>' + (failures != null ? escHtml(failures) : '—') + '</td>' +
        '<td>' + (err ? escHtml(err) : '—') + '</td>' +
        '</tr>';
    }).join('');
  } else {
    body.innerHTML = '<tr><td colspan="4" class="empty-state">' +
      'No per-endpoint data reported yet.</td></tr>';
  }

  // 429 / backoff signals: an endpoint cooling down, a degraded RPC with a
  // 429 in the last error, or an explicit backend backoff flag.
  if (!cooling && state.rpcStatus === 'degraded' && state.lastError &&
      /429/.test(String(state.lastError))) cooling = true;
  if (!cooling && (data.cooling_down || data.backoff || data.backoff_until ||
      data.rate_limited || data.rotating)) cooling = true;

  // Update the note in place — never a toast per poll.
  if (cooling) {
    note.textContent = 'Rate-limited — rotated to next RPC, backing off';
    note.classList.add('visible');
    note.hidden = false;
  } else {
    note.classList.remove('visible');
    note.hidden = true;
  }
}

/* ---------- status ---------- */

function renderStatus(data) {
  state.running = !!data.running;
  state.mode = String(data.mode || 'unknown').toLowerCase();
  state.rpcStatus = String(data.rpc_status || 'unknown').toLowerCase();
  state.lastError = data.last_error != null ? String(data.last_error) : null;
  state.rpcDown = isRpcDown(state.mode, state.rpcStatus);
  if (data.scan_interval_sec) state.scanIntervalSec = Number(data.scan_interval_sec);
  var effective = firstPresent(data.effective_scan_interval_sec, data.effective_interval_sec);
  state.effectiveScanIntervalSec = effective != null ? Number(effective) : null;

  renderModeBadge();

  var runningEl = $('status-running');
  runningEl.textContent = state.running ? 'Running' : 'Stopped';
  runningEl.className = 'pill ' + (state.running ? 'running' : 'stopped');

  var rpcEl = $('status-rpc');
  if (state.rpcStatus === 'ok') {
    rpcEl.textContent = 'ok';
    rpcEl.className = 'pill ok';
  } else if (state.rpcStatus === 'degraded') {
    rpcEl.textContent = 'degraded';
    rpcEl.className = 'pill degraded';
  } else if (state.rpcStatus === 'error' || state.rpcStatus === 'down') {
    rpcEl.textContent = state.rpcStatus;
    rpcEl.className = 'pill error';
  } else {
    rpcEl.textContent = '—';
    rpcEl.className = 'pill unknown';
  }

  $('status-block').textContent = data.block_number != null ? String(data.block_number) : '—';
  $('status-latency').textContent = data.latency_ms != null ? Number(data.latency_ms).toFixed(0) + ' ms' : '—';
  $('status-last-scan').textContent = fmtTime(data.last_scan_at);
  $('status-scan-count').textContent = String(data.scan_count || 0);
  $('status-opps-found').textContent = String(data.opportunities_found || 0);
  $('status-pairs-scanned').textContent = String(data.pairs_scanned || 0);

  var scansOk = firstPresent(data.scans_ok, data.scans_succeeded, data.successful_scans);
  var scansFailed = firstPresent(data.scans_failed, data.failed_scans, data.scans_failed_count);
  $('status-scans-ok').textContent = scansOk != null ? String(scansOk) : '—';
  $('status-scans-failed').textContent = scansFailed != null ? String(scansFailed) : '—';

  var effEl = $('status-effective-interval');
  if (state.effectiveScanIntervalSec != null) {
    effEl.textContent = state.effectiveScanIntervalSec + 's' +
      (state.scanIntervalSec && state.effectiveScanIntervalSec !== state.scanIntervalSec
        ? ' (configured ' + state.scanIntervalSec + 's)' : '');
  } else if (data.scan_interval_sec != null) {
    effEl.textContent = Number(data.scan_interval_sec) + 's';
  } else {
    effEl.textContent = '—';
  }

  var unreliable = data.unreliable_pairs;
  $('status-unreliable-pairs').textContent =
    Array.isArray(unreliable) ? (unreliable.length ? unreliable.join(', ') : 'None') : '—';

  var errRow = $('status-last-error-row');
  if (state.lastError) {
    $('status-last-error').textContent = state.lastError;
    errRow.hidden = false;
  } else {
    errRow.hidden = true;
  }

  renderRpcPanel(data);

  $('btn-start').disabled = state.running;
  $('btn-stop').disabled = !state.running;
  var refreshSec = state.effectiveScanIntervalSec || state.scanIntervalSec;
  $('refresh-note').textContent = 'Auto-refresh: every ' + refreshSec + 's';

  if (state.rpcDown) {
    showRpcDownBanner(state.lastError);
    clearStaleOpportunities();
  } else {
    hideErrorBanner();
  }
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
  if (state.rpcDown) {
    card.classList.add('none');
    content.innerHTML = '<p class="empty-state">No live data — RPC down.</p>';
    return;
  }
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

  if (state.rpcDown) {
    body.innerHTML = '<tr><td colspan="10" class="empty-state">No live data — RPC down</td></tr>';
  } else if (!rows.length) {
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
  $('opps-count').textContent = state.rpcDown
    ? '0 shown / 0 total · RPC down — stale data cleared'
    : rows.length + ' shown / ' + state.opportunities.length + ' total' +
      (state.scannedAt ? ' · scanned at ' + fmtTime(state.scannedAt) : '');
}

async function loadOpportunities() {
  var data = await fetchJson('/api/opportunities');
  // A no-live-data payload must never repopulate the table.
  var m = String(data.mode || '').toLowerCase();
  if (isRpcDown(m, null)) {
    state.rpcDown = true;
    state.mode = 'error';
    renderModeBadge();
    showRpcDownBanner(state.lastError);
    clearStaleOpportunities();
    return;
  }
  if (state.rpcDown) {
    // /api/status already said the RPC is down: do not show rows that may
    // predate the outage.
    clearStaleOpportunities();
    return;
  }
  state.opportunities = Array.isArray(data.opportunities) ? data.opportunities : [];
  state.best = data.best || null;
  state.scannedAt = data.scanned_at || null;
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
  setBool('env-bsc-rpc-urls', !!firstPresent(config.bsc_rpc_urls_set, config.bsc_rpc_urls));
  setBool('env-scan-interval', config.scan_interval_sec != null);
  setBool('env-trade-size', config.trade_size_usd != null);
  setBool('env-min-profit', config.min_profit_usd != null);
  setBool('env-min-spread', config.min_spread_pct != null);
}

async function loadConfig() {
  var data = await fetchJson('/api/config');
  renderEnvStatus(data);
  // Prefill settings + filters from backend config (RPC inputs stay blank:
  // their values are never displayed back).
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
    if (!state.rpcDown) hideErrorBanner();
  } catch (err) {
    showApiBanner('API unreachable — retrying automatically. (' + err.message + ')');
  }
}

function schedulePolling() {
  if (state.pollTimer) window.clearInterval(state.pollTimer);
  var sec = state.effectiveScanIntervalSec || state.scanIntervalSec;
  var ms = Math.min(Math.max(sec, 5), 60) * 1000;
  state.pollTimer = window.setInterval(refreshAll, ms);
  $('refresh-note').textContent = 'Auto-refresh: every ' + sec + 's';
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
  var rpcUrlsRaw = $('setting-rpc-urls').value.trim();
  var rpcUrls = rpcUrlsRaw
    ? rpcUrlsRaw.split(',').map(function (s) { return s.trim(); }).filter(function (s) { return s; })
    : [];
  var tradeSize = Number($('setting-trade-size').value);
  var interval = Number($('setting-scan-interval').value);
  var minProfit = Number($('setting-min-profit').value);
  var minSpread = Number($('setting-min-spread').value);

  if ($('setting-scan-interval').value !== '' && (isNaN(interval) || interval < 5 || interval > 60)) {
    showToast('Scan interval must be between 5 and 60 seconds.', true);
    return;
  }
  for (var i = 0; i < rpcUrls.length; i++) {
    if (!/^https?:\/\//.test(rpcUrls[i])) {
      showToast('Each BSC RPC URL must start with http:// or https://.', true);
      return;
    }
  }

  var payload = {};
  if (rpcUrl) payload.bsc_rpc_url = rpcUrl; // omitted when blank = keep default; never echoed back
  if (rpcUrls.length) payload.bsc_rpc_urls = rpcUrls;
  if (!isNaN(tradeSize)) payload.trade_size_usd = tradeSize;
  if (!isNaN(interval)) payload.scan_interval_sec = interval;
  if (!isNaN(minProfit)) payload.min_profit_usd = minProfit;
  if (!isNaN(minSpread)) payload.min_spread_pct = minSpread;

  try {
    await postConfig(payload);
    // Never keep/display RPC URL values after saving.
    $('setting-rpc-url').value = '';
    $('setting-rpc-urls').value = '';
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
