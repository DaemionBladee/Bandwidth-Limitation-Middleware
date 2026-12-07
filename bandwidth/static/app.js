/* Bandwidth Engine. Native event streaming; no periodic page or table reloads. */
'use strict';
const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const icon = (name) => `<svg aria-hidden="true"><use href="#i-${name}"/></svg>`;
const esc = (value) =>
  String(value ?? '').replace(
    /[&<>"']/g,
    (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c],
  );
const storage = {
  get(key) {
    try {
      return localStorage.getItem(`bandwidth.${key}`);
    } catch {
      return null;
    }
  },
  set(key, value) {
    try {
      localStorage.setItem(`bandwidth.${key}`, value);
    } catch {
      /* Private browser storage. */
    }
  },
};
let accountAccess = null;
let csrf = '',
  snapshot = null,
  policies = [],
  users = [],
  timezones = ['UTC'];
let activeTab = 'overview',
  activeFilter = 'all',
  chartMode = 'both',
  selectedDay = null;
let stream = null,
  streamVersion = 0,
  loggedIn = false,
  lastUpdated = null;
let detailUserId = null,
  detailTab = 'usage',
  detailHistory = null,
  historyRequest = 0;
let resetRequest = null,
  menuUserId = null,
  menuAnchor = null;
let policyPurpose = 'policy',
  defaultChoice = null,
  policyToRemove = null;
let displayZone = storage.get('timezone') || Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
const pageDefaults = { subscribers: 25, endpoints: 25, policies: 15, audit: 10, admins: 10, history: 10 };
const pageSizes = Object.fromEntries(
  Object.entries(pageDefaults).map(([key, fallback]) => {
    const saved = Number(storage.get(`page-size.${key}`));
    return [key, Number.isInteger(saved) && saved >= 1 && saved <= 100 ? saved : fallback];
  }),
);
const pageLists = {
  subscribers: { label: 'Subscribers', unit: 'subscribers', sizeKey: 'subscribers' },
  endpoints: { label: 'Endpoints', unit: 'endpoints', sizeKey: 'endpoints' },
  policies: { label: 'Policies', unit: 'policies', sizeKey: 'policies' },
  audit: { label: 'Change history', unit: 'changes', sizeKey: 'audit' },
  admins: { label: 'Accounts', unit: 'accounts', sizeKey: 'admins' },
  periods: { label: 'Quota periods', unit: 'periods', sizeKey: 'history' },
  resets: { label: 'Usage resets', unit: 'resets', sizeKey: 'history' },
  attempts: { label: 'Enforcement attempts', unit: 'attempts', sizeKey: 'history' },
};
const listPages = Object.fromEntries(Object.keys(pageLists).map((key) => [key, 1]));
const listTotals = {};
const zoneSupport = new Map(),
  formatters = new Map(),
  offsets = new Map();
let offsetMinute = 0;
const formatter = (key, options) => {
  if (!formatters.has(key)) formatters.set(key, new Intl.DateTimeFormat(undefined, options));
  return formatters.get(key);
};
const supportedZone = (zone) => {
  if (!zoneSupport.has(zone)) {
    try {
      new Intl.DateTimeFormat('en', { timeZone: zone });
      zoneSupport.set(zone, true);
    } catch {
      zoneSupport.set(zone, false);
    }
  }
  return zoneSupport.get(zone);
};
if (!supportedZone(displayZone)) displayZone = 'UTC';
const bytes = (n) => {
  const value = Number(n || 0);
  const scale =
    value >= 1e12
      ? [1e12, 'TB']
      : value >= 1e9
        ? [1e9, 'GB']
        : value >= 1e6
          ? [1e6, 'MB']
          : value >= 1e3
            ? [1e3, 'KB']
            : [1, 'B'];
  return `${(value / scale[0]).toLocaleString(undefined, { maximumFractionDigits: 2 })} ${scale[1]}`;
};
const gb = (n) => `${Number((n || 0) / 1e9).toLocaleString(undefined, { maximumFractionDigits: 2 })} GB`;
const num = (n) => Number(n || 0).toLocaleString(undefined, { maximumFractionDigits: 2 });
const date = (value, zone = displayZone, full = false) =>
  value
    ? formatter(`date:${zone}:${full}`, {
        month: 'short',
        day: 'numeric',
        ...(full ? { year: 'numeric' } : {}),
        hour: '2-digit',
        minute: '2-digit',
        timeZone: supportedZone(zone) ? zone : 'UTC',
        hourCycle: 'h23',
      }).format(new Date(value))
    : '—';
function localDateTime(value, zone) {
  if (!value) return '';
  const parts = formatter(`local-date-time:${zone}`, {
    timeZone: supportedZone(zone) ? zone : 'UTC',
    calendar: 'iso8601',
    numberingSystem: 'latn',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hourCycle: 'h23',
  }).formatToParts(new Date(value));
  const { year, month, day, hour, minute, second } = Object.fromEntries(parts.map(({ type, value }) => [type, value]));
  return `${year.padStart(4, '0')}-${month}-${day}T${hour}:${minute}:${second}`;
}
const zoneOffset = (zone) => {
  const minute = Math.floor(Date.now() / 60000);
  if (minute !== offsetMinute) {
    offsets.clear();
    offsetMinute = minute;
  }
  if (!offsets.has(zone)) {
    try {
      offsets.set(
        zone,
        new Intl.DateTimeFormat('en', { timeZone: zone, timeZoneName: 'longOffset' })
          .formatToParts(new Date())
          .find((p) => p.type === 'timeZoneName')
          .value.replace('GMT', 'UTC')
          .replace(/^UTC$/, 'UTC+00:00'),
      );
    } catch {
      offsets.set(zone, '');
    }
  }
  return offsets.get(zone);
};
const zoneLabel = (zone) => `${zone.replaceAll('_', ' ')} · ${zoneOffset(zone)}`;
const badge = (text, kind = '') => `<span class="badge ${kind}">${esc(text)}</span>`;
const percent = (user) =>
  user.quota_bytes ? Math.min(100, Math.max(0, (user.used_bytes * 100) / user.quota_bytes)) : 0;
const userById = (id) => users.find((user) => user.id === Number(id));
const hasAttention = (user) => Boolean(user.ise && user.ise.status !== 'confirmed');
const isLimited = (user) => user.ise?.desired.mode === 'LIMITED';
const isNormal = (user) => Boolean(user.policy) && user.ise?.desired.mode === 'NORMAL';
const initials = (username) =>
  username
    .split(/[@.\s_-]/)
    .filter(Boolean)
    .slice(0, 2)
    .map((s) => s[0])
    .join('')
    .toUpperCase() || 'S';
function setText(selector, value) {
  const element = $(selector);
  if (element.textContent !== String(value)) element.textContent = value;
}
const isAdmin = () => accountAccess?.role === 'admin';
const can = (permission) => isAdmin() || Boolean(accountAccess?.permissions?.includes(permission));
const canDeleteSubscriber = (user) => Boolean(user?.manually_added) && can('subscribers.delete');
function applyAccess() {
  $$('[data-permission]').forEach((node) => {
    const context = node.dataset.pageAction;
    node.hidden = !can(node.dataset.permission)
      || Boolean(context && !context.split(' ').includes(activeTab))
      || (node.hasAttribute('data-manual-subscriber') && !userById(menuUserId)?.manually_added);
  });
  $$('[data-admin-only]').forEach((node) => {
    node.hidden = !isAdmin() || Boolean(node.dataset.pageAction && node.dataset.pageAction !== activeTab);
  });
  for (const selector of ['#new-user', '#new-policy', '#preferences']) {
    $(selector).disabled = !snapshot;
  }
  $('#audit-category option[value="security"]').hidden = !isAdmin();
  if (!isAdmin() && $('#audit-category').value === 'security') {
    $('#audit-category').value = 'all';
    listPages.audit = 1;
  }
  $('#mock-usage').hidden = !can('accounting.submit') || snapshot?.status.accounting_source !== 'mock';
  setText(
    '#account-role-label',
    isAdmin()
      ? 'Admin · full access'
      : (accountAccess?.permissions?.length || 0) > 1
        ? 'User · assigned permissions'
        : 'User · read only',
  );
  $('#account-access-note').hidden = isAdmin();
  setText(
    '#account-access-note',
    (accountAccess?.permissions?.length || 0) > 1
      ? 'User access: reading is enabled. Additional actions are limited to the permissions assigned by your Admin.'
      : 'Read-only access: you can view dashboard data. An Admin can assign additional permissions.',
  );
  const policyAction = `${policyPurpose === 'default' ? 'default_plan' : 'policies'}.${$('#policy-form').elements.id.value ? 'update' : 'create'}`;
  const guarded = {
    '#policy-dialog': can(policyAction),
    '#user-dialog': can('subscribers.create'),
    '#subscriber-delete-dialog': can('subscribers.delete'),
    '#assignment-dialog': can('assignments.update'),
    '#reset-dialog': can('usage.reset'),
    '#usage-dialog': can('accounting.submit'),
    '#admin-dialog': isAdmin(),
    '#account-delete-dialog': isAdmin(),
    '#policy-remove-dialog': can('policies.delete'),
    '#default-choice-dialog': can(
      defaultChoice?.policyId
        ? defaultChoice.configured
          ? 'default_plan.update'
          : 'default_plan.create'
        : 'default_plan.delete',
    ),
  };
  Object.entries(guarded).forEach(([selector, allowed]) => {
    if (!allowed && $(selector).open) $(selector).close();
  });
}
function showError(message) {
  $('#app-error').textContent = message;
  $('#app-error').hidden = !message;
}
function toast(message, error = false) {
  const node = document.createElement('div');
  node.className = `toast ${error ? 'error-toast' : ''}`;
  node.innerHTML = `${icon(error ? 'alert' : 'check')}<span>${esc(message)}</span><button aria-label="Dismiss notification">${icon('close')}</button>`;
  $('button', node).addEventListener('click', () => node.remove());
  $('#toast-stack').append(node);
  while ($('#toast-stack').children.length > 2) $('#toast-stack').firstElementChild.remove();
  setTimeout(() => node.remove(), 5500);
}
function openDialog(selector) {
  const dialog = $(selector),
    error = $('.form-error', dialog);
  if (error) error.textContent = '';
  if (!dialog.open) dialog.showModal();
}
function closeMenu() {
  const menu = $('#subscriber-actions');
  if (menu.matches(':popover-open')) menu.hidePopover();
}
function closeSession() {
  loggedIn = false;
  disconnectStream();
  csrf = '';
  snapshot = null;
  users = [];
  policies = [];
  accountAccess = null;
  $('#admin-list').replaceChildren();
  $$('dialog[open]').forEach((d) => d.close());
  closeMenu();
  $('#app-view').hidden = true;
  $('#login-view').hidden = false;
  $('#login-form').password.value = '';
}
async function api(path, options = {}) {
  const response = await fetch(`/api${path}`, {
    ...options,
    headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf, ...options.headers },
  });
  if (!response.ok) {
    let message;
    try {
      message = (await response.json()).detail;
    } catch {
      message = `Request failed (${response.status})`;
    }
    if (Array.isArray(message))
      message = message.map((e) => `${e.loc.slice(1).join('.')}: ${e.msg}`).join('\n');
    if (response.status === 401 && path !== '/login') closeSession();
    const error = new Error(message || 'Request failed');
    error.status = response.status;
    throw error;
  }
  return response.status === 204 ? null : response.json();
}
function formHandler(selector, handler) {
  $(selector).addEventListener('submit', async (event) => {
    event.preventDefault();
    const form = event.target,
      button = $('button[type="submit"]', form),
      label = button.innerHTML;
    const error = $('.form-error', form) || $('#login-error');
    error.textContent = '';
    button.disabled = true;
    button.textContent = 'Please wait…';
    try {
      await handler(form);
    } catch (failure) {
      error.textContent = failure.message;
      error.scrollIntoView({ block: 'nearest' });
    } finally {
      button.disabled = false;
      button.innerHTML = label;
    }
  });
}
// Reconcile only changed keyed nodes. Unchanged rows, focus, open audit details,
// scroll position, searches, and form controls survive incoming snapshots.
function patchList(parent, items, keyOf, html, signatureOf = (item) => JSON.stringify(item)) {
  const existing = new Map([...parent.children].map((node) => [node.dataset.key, node]));
  const wanted = new Set();
  items.forEach((item, index) => {
    const key = String(keyOf(item)),
      signature = signatureOf(item);
    wanted.add(key);
    let node = existing.get(key);
    if (!node || node.dataset.signature !== signature) {
      const focusIndex = node?.contains(document.activeElement)
        ? $$('button', node).indexOf(document.activeElement)
        : -1;
      const template = document.createElement('template');
      template.innerHTML = html(item).trim();
      const next = template.content.firstElementChild;
      next.dataset.key = key;
      next.dataset.signature = signature;
      if (node) {
        node.replaceWith(next);
      }
      node = next;
      if (focusIndex >= 0) $$('button', node)[focusIndex]?.focus({ preventScroll: true });
    }
    if (parent.children[index] !== node) parent.insertBefore(node, parent.children[index] || null);
  });
  [...parent.children].forEach((node) => {
    if (!wanted.has(node.dataset.key)) node.remove();
  });
}
function pageItems(key, items) {
  const size = pageSizes[pageLists[key].sizeKey],
    pages = Math.max(1, Math.ceil(items.length / size));
  listPages[key] = Math.max(1, Math.min(listPages[key], pages));
  listTotals[key] = items.length;
  return items.slice((listPages[key] - 1) * size, listPages[key] * size);
}
function renderPager(key) {
  const parent = $(`[data-pagination="${key}"]`);
  if (!parent) return;
  const { label, unit, sizeKey } = pageLists[key],
    size = pageSizes[sizeKey],
    total = listTotals[key] || 0;
  const pages = Math.max(1, Math.ceil(total / size)),
    page = listPages[key];
  parent.hidden = total === 0;
  if (!parent.children.length) {
    parent.setAttribute('role', 'navigation');
    parent.setAttribute('aria-label', `${label} pagination`);
    parent.innerHTML = `<span class="page-summary" role="status"></span><div class="page-controls"><label class="page-size-label">Per page<input type="number" min="1" max="100" step="1" inputmode="numeric" data-page-size="${key}" aria-label="${label} per page" title="Choose 1–100 items per page"></label><div class="page-navigation"><button class="pagination-button" data-page-step="-1" data-page-list="${key}" aria-label="Previous ${label.toLowerCase()} page">${icon('chevron-left')}</button><label>Page<input type="number" min="1" step="1" inputmode="numeric" data-page-jump="${key}" aria-label="${label} page"></label><span class="page-total"></span><button class="pagination-button" data-page-step="1" data-page-list="${key}" aria-label="Next ${label.toLowerCase()} page">${icon('chevron-right')}</button></div></div>`;
  }
  const summary = total
    ? `${(page - 1) * size + 1}–${Math.min(page * size, total)} of ${total} ${unit}`
    : `0 ${unit}`;
  if ($('.page-summary', parent).textContent !== summary) $('.page-summary', parent).textContent = summary;
  $('.page-total', parent).textContent = `of ${pages}`;
  $('.page-navigation', parent).hidden = pages === 1;
  const sizeInput = $('[data-page-size]', parent),
    pageInput = $('[data-page-jump]', parent);
  if (document.activeElement !== sizeInput) {
    sizeInput.value = size;
    sizeInput.setCustomValidity('');
  }
  pageInput.max = pages;
  pageInput.disabled = !total;
  if (document.activeElement !== pageInput) {
    pageInput.value = page;
    pageInput.setCustomValidity('');
  }
  $('[data-page-step="-1"]', parent).disabled = page <= 1;
  $('[data-page-step="1"]', parent).disabled = page >= pages;
}
function renderPagedList(key) {
  ({
    subscribers: renderUsers,
    endpoints: renderEndpoints,
    policies: renderPolicies,
    audit: renderAudit,
    admins: renderAdmins,
    periods: renderHistory,
    resets: renderHistory,
    attempts: renderHistory,
  })[key]();
}
function savePageSize(sizeKey, size) {
  pageSizes[sizeKey] = size;
  storage.set(`page-size.${sizeKey}`, size);
  Object.entries(pageLists).forEach(([key, list]) => {
    if (list.sizeKey === sizeKey) listPages[key] = 1;
  });
}
function setConnection(state) {
  const pill = $('#live-status');
  pill.className = `live-pill ${state === 'live' ? '' : state === 'paused' || state === 'connecting' ? 'connecting' : 'offline'}`;
  $('b', pill).textContent = {
    live: 'Live updates',
    connecting: 'Connecting',
    paused: 'Paused',
    offline: 'Reconnecting',
  }[state];
  $('#connection-warning').hidden = state !== 'offline';
}
function disconnectStream() {
  if (stream) stream.close();
  stream = null;
}
function connectStream() {
  disconnectStream();
  if (!loggedIn || document.hidden) return;
  setConnection('connecting');
  const source = new EventSource(`/api/events?timezone=${encodeURIComponent(displayZone)}`);
  stream = source;
  source.addEventListener('dashboard', (event) => {
    if (stream !== source) return;
    try {
      streamVersion++;
      applySnapshot(JSON.parse(event.data));
      setConnection('live');
    } catch (error) {
      showError(`Could not display a live update: ${error.message}`);
    }
  });
  source.addEventListener('session-expired', () => {
    closeSession();
    $('#login-error').textContent = 'Your session expired. Please sign in again.';
  });
  source.onerror = async () => {
    if (stream !== source || !loggedIn) return;
    setConnection('offline');
    // EventSource does not expose HTTP status. A revoked session must stop retries.
    try {
      await api('/session');
    } catch (error) {
      if (error.status !== 401) return;
    }
  };
}
async function syncSnapshot() {
  const revision = streamVersion,
    zone = displayZone;
  const data = await api(`/dashboard?timezone=${encodeURIComponent(zone)}`);
  if (loggedIn && zone === displayZone && revision === streamVersion) applySnapshot(data);
}
async function enterApp() {
  const session = await api('/session');
  csrf = session.csrf || '';
  loggedIn = true;
  accountAccess = session;
  applyAccess();
  $('#main-content').setAttribute('aria-busy', 'true');
  showError('');
  setText('#admin-name', session.username);
  setText('#admin-avatar', initials(session.username));
  setTab(location.hash.slice(1) || 'overview', false);
  setConnection('connecting');
  $('#login-view').hidden = true;
  $('#app-view').hidden = false;
  $('#loading-state').hidden = Boolean(snapshot);
  const [zones] = await Promise.all([api('/timezones'), syncSnapshot()]);
  timezones = zones.filter(supportedZone);
  if (!timezones.includes(displayZone)) displayZone = 'UTC';
  populateZoneSelect($('#display-timezone'), '', displayZone);
  updateClock();
  connectStream();
}
function setTab(tab, push = true) {
  if (!['overview', 'subscribers', 'endpoints', 'policies', 'audit', 'admins'].includes(tab)) tab = 'overview';
  if (tab === 'admins' && !isAdmin()) tab = 'overview';
  activeTab = tab;
  $('#overview-tab').hidden = !snapshot || !['overview', 'subscribers'].includes(tab);
  $('#endpoints-tab').hidden = !snapshot || tab !== 'endpoints';
  $('#policies-tab').hidden = !snapshot || tab !== 'policies';
  $('#audit-tab').hidden = !snapshot || tab !== 'audit';
  $('#admins-tab').hidden = !snapshot || tab !== 'admins';
  for (const id of ['overview-metrics', 'overview-charts', 'overview-operations'])
    $(`#${id}`).hidden = tab !== 'overview';
  $('#subscribers-panel').hidden = tab !== 'subscribers';
  $$('[data-tab]').forEach((button) => {
    const isCurrent = button.dataset.tab === tab;
    button.classList.toggle('active', isCurrent);
    if (isCurrent) button.setAttribute('aria-current', 'page');
    else button.removeAttribute('aria-current');
  });
  const labels = {
    overview: ['Network overview', 'Quota usage, enforcement, and accounting activity.'],
    subscribers: ['Subscribers', 'Quota usage and enforcement by Wi-Fi account.'],
    endpoints: ['Connected endpoints', 'Device sessions reported by Cisco ISE.'],
    policies: [
      'Policy library',
      snapshot?.status.ise_live_adapter === 'cisco-ise-anc'
        ? 'Quota allowances, reset schedules, and their Cisco ISE ANC policies.'
        : 'Quota allowances, speed profiles, and reset schedules.',
    ],
    audit: ['Change history', 'Configuration and administrative changes.'],
    admins: ['Accounts', 'Sign-in access and permissions for this dashboard.'],
  };
  setText('#page-title', labels[tab][0]);
  setText('#page-description', labels[tab][1]);
  applyAccess();
  if (push && location.hash !== `#${tab}`) history.pushState(null, '', `#${tab}`);
}
function applySnapshot(data) {
  const firstSnapshot = !snapshot;
  const previousUser = detailUserId && userById(detailUserId),
    previousAudit = snapshot?.audit[0]?.id;
  snapshot = data;
  users = data.users;
  policies = data.policies;
  accountAccess = data.access;
  lastUpdated = new Date();
  setText('#admin-name', accountAccess.username);
  setText('#admin-avatar', initials(accountAccess.username));
  if (activeTab === 'admins' && !isAdmin()) setTab('overview');
  else if (firstSnapshot) setTab(activeTab, false);
  $('#loading-state').hidden = true;
  $('#main-content').removeAttribute('aria-busy');
  const mock = data.status.ise_mode === 'mock';
  const anc = data.status.enforcement_adapter === 'cisco-ise-anc';
  $('#integration-title').dataset.mode = mock ? 'mock' : 'live';
  setText('#integration-title', mock ? 'Mock enforcement' : anc ? 'Cisco ISE ANC' : 'Live ISE');
  setText('#accounting-mode', data.status.accounting_source);
  $('#mock-usage').hidden = data.status.accounting_source !== 'mock';
  renderMetrics();
  renderEndpoints();
  renderUsers();
  renderPolicies();
  renderDefaultPlan();
  renderAudit();
  renderAdmins();
  renderTraffic();
  renderWorkers();
  if (detailUserId && $('#subscriber-dialog').open) {
    const user = userById(detailUserId);
    if (!user) $('#subscriber-dialog').close();
    else {
      renderDetail();
      if (JSON.stringify(previousUser) !== JSON.stringify(user) || previousAudit !== data.audit[0]?.id)
        loadHistory(detailUserId);
    }
  }
  applyAccess();
  updateClock();
}
function renderMetrics() {
  const upload = users.reduce((n, u) => n + u.upload_bytes, 0),
    download = users.reduce((n, u) => n + u.download_bytes, 0),
    attention = users.filter(hasAttention).length,
    failed = users.filter((u) => u.ise?.status === 'failed').length;
  setText('#stat-users', users.length);
  setText('#nav-user-count', users.length);
  setText('#stat-assigned', `${users.filter((u) => u.policy).length} assigned`);
  setText('#stat-usage', bytes(upload + download));
  setText('#stat-upload', `Up ${bytes(upload)}`);
  setText('#stat-download', `Down ${bytes(download)}`);
  setText('#stat-limited', users.filter(isLimited).length);
  setText('#stat-pending', attention);
  setText('#stat-failed', `${attention - failed} pending · ${failed} failed`);
  const groups = [
    ['Normal', users.filter((u) => isNormal(u) && !hasAttention(u)).length, 'normal'],
    ['Limited', users.filter((u) => isLimited(u) && !hasAttention(u)).length, 'limited'],
    ['Pending or failed', attention, 'pending'],
    ['Unassigned', users.filter((u) => !u.policy && !hasAttention(u)).length, 'unassigned'],
  ];
  patchList(
    $('#mode-legend'),
    groups,
    (row) => row[2],
    ([label, count, kind]) => `<div class="status-row" data-status="${kind}"><dt>${label}</dt><dd>${num(count)}</dd></div>`,
  );
}
function renderEndpoints() {
  const { enabled, devices, timeout_minutes: timeout } = snapshot.connected_endpoints;
  setText('#stat-endpoints', enabled ? `${num(devices.length)} connected` : 'Set up ISE endpoints');
  for (const selector of ['#nav-endpoint-count', '#endpoint-count']) {
    $(selector).hidden = !enabled;
    setText(selector, num(devices.length));
  }
  setText('#endpoint-window', enabled ? `Sessions expire after ${num(timeout)} minutes without an update.` : '');
  $('#endpoint-setup').hidden = enabled;
  $('#endpoint-empty').hidden = !enabled || devices.length > 0;
  $('#endpoint-table').hidden = !devices.length;
  $('[data-pagination="endpoints"]').hidden = !devices.length;
  patchList(
    $('#endpoint-rows'),
    pageItems('endpoints', devices),
    (device) => device.key,
    (device) => `<tr role="row">
      <th role="rowheader" scope="row">${esc(device.username)}</th>
      <td role="cell" class="address"><span class="mobile-cell-label" aria-hidden="true">Client MAC</span>${esc(device.mac || '—')}</td>
      <td role="cell" class="address"><span class="mobile-cell-label" aria-hidden="true">IPv4</span>${esc(device.ipv4 || '—')}</td>
      <td role="cell" class="address"><span class="mobile-cell-label" aria-hidden="true">IPv6</span>${esc(device.ipv6 || '—')}</td>
      <td role="cell"><span class="mobile-cell-label" aria-hidden="true">Session transfer</span>
        <strong>${bytes(device.upload_bytes + device.download_bytes)}</strong>
        <small>↑ ${bytes(device.upload_bytes)} · ↓ ${bytes(device.download_bytes)}</small>
      </td>
      <td role="cell"><span class="mobile-cell-label" aria-hidden="true">Last reported</span><time datetime="${esc(device.observed_at)}">${date(device.observed_at)}</time></td>
    </tr>`,
    (device) => JSON.stringify([device, displayZone]),
  );
  renderPager('endpoints');
}
function displayedUsage(user) {
  return user.period_active ? user.used_bytes : user.recorded_upload_bytes + user.recorded_download_bytes;
}
function filteredUsers() {
  const query = $('#subscriber-search').value.trim().toLowerCase();
  const match = (user) =>
    ({
      all: true,
      normal: isNormal(user),
      limited: isLimited(user),
      attention: hasAttention(user),
      unassigned: !user.policy,
    })[activeFilter];
  const list = users.filter(
    (user) => match(user) && `${user.username} ${user.policy || ''}`.toLowerCase().includes(query),
  );
  const sort = $('#subscriber-sort').value;
  return list.sort((a, b) =>
    sort === 'usage'
      ? displayedUsage(b) - displayedUsage(a) || a.username.localeCompare(b.username)
      : sort === 'reset'
        ? (a.next_reset ? new Date(a.next_reset).getTime() : Infinity) -
            (b.next_reset ? new Date(b.next_reset).getTime() : Infinity) ||
          a.username.localeCompare(b.username)
        : a.username.localeCompare(b.username),
  );
}
const policyRateFields = ['normal_download', 'normal_upload', 'limited_download', 'limited_upload'];
let ancPolicyRequest = 0;
function usesANC(spec) {
  return snapshot.status.ise_live_adapter === 'cisco-ise-anc' ||
    Boolean(spec && (spec.anc_policy_name || spec.normal_download_kbps == null));
}
function requestedProfile(state) {
  if (!state) return '—';
  const target = state.desired;
  if (state.adapter === 'cisco-ise-anc' || usesANC() || target.anc_policy_name || target.download_kbps == null)
    return target.mode === 'NORMAL' ? 'Normal ISE access' : target.anc_policy_name || 'Default ANC policy';
  return `↓ ${num(target.download_kbps / 1000)} / ↑ ${num(target.upload_kbps / 1000)} Mbps`;
}
function renderUserRow(user) {
  const state = user.ise,
    mode = state?.desired.mode;
  const enforcement = state
    ? badge(
        `${state.adapter === 'mock' ? 'MOCK · ' : ''}${state.status}`,
        state.status === 'failed' ? 'danger' : state.status === 'pending' ? 'warning' : 'neutral',
      )
    : badge('Not assigned', 'neutral');
  const oldConfirmation =
    state?.confirmed && state.confirmed_generation !== state.generation
      ? `<span class="state-note">Last ${esc(state.confirmed_adapter || 'unknown')} · ${esc(state.confirmed.mode)}</span>`
      : '';
  const hasRowActions = canDeleteSubscriber(user) || ['assignments.update', 'usage.reset', 'enforcement.reconcile'].some(can);
  return `<tr role="row">
    <td role="cell" class="subscriber-cell">
      <div class="subscriber-identity">
        <div>
          <button class="subscriber-name" data-detail="${user.id}">${esc(user.username)}</button>
          <small>${esc(user.policy || 'No policy assigned')}${user.policy && !user.enabled ? ' · disabled' : ''}</small>
          ${user.pending.length ? '<span class="state-note">Policy change scheduled</span>' : ''}
        </div>
      </div>
    </td>
    <td role="cell" class="allowance-cell">
      <span class="mobile-cell-label" aria-hidden="true">Usage</span>
      ${user.period_active ? `
      <div class="usage-amount">
        <span>${bytes(user.used_bytes)}</span>
        <small>/ ${user.quota_bytes ? bytes(user.quota_bytes) : '—'}</small>
      </div>
      <div class="meter ${percent(user) >= 100 ? 'over' : ''}"><span></span></div>
      <small>${bytes(user.remaining_bytes)} remaining</small>
      ` : `
      <strong>${bytes(displayedUsage(user))}</strong>
      <small>Recorded · last 7 days</small>
      <span class="speed-values">↑ ${bytes(user.recorded_upload_bytes)} · ↓ ${bytes(user.recorded_download_bytes)}</span>
      `}
    </td>
    <td role="cell">
      <span class="mobile-cell-label" aria-hidden="true">Profile</span>
      ${mode ? badge(mode, mode === 'LIMITED' ? 'warning' : '') : '—'}
      ${state ? `<span class="speed-values">${esc(requestedProfile(state))}</span>` : ''}
    </td>
    <td role="cell" title="${esc(state?.last_error || '')}">
      <span class="mobile-cell-label" aria-hidden="true">Enforcement</span>
      ${enforcement}${oldConfirmation}
      ${state?.last_error ? `<span class="state-note">${esc(state.last_error)}</span>` : ''}
    </td>
    <td role="cell" class="next-reset" title="Policy timezone: ${esc(user.timezone || '—')}">
      <span class="mobile-cell-label" aria-hidden="true">Next reset · ${esc(displayZone)}</span>
      ${date(user.next_reset)}
      <small data-countdown="${esc(user.next_reset || '')}">—</small>
    </td>
    <td role="cell" class="subscriber-actions">
      <div class="row-actions">
        <button class="text-button" data-detail="${user.id}">History</button>
        <button class="icon-button" ${hasRowActions ? '' : 'hidden'} data-menu="${user.id}"
          aria-label="Actions for ${esc(user.username)}">${icon('dots')}</button>
      </div>
    </td>
  </tr>`;
}
function renderUsers() {
  const counts = {
    all: users.length,
    normal: users.filter(isNormal).length,
    limited: users.filter(isLimited).length,
    attention: users.filter(hasAttention).length,
    unassigned: users.filter((u) => !u.policy).length,
  };
  $$('[data-filter]').forEach((button) => {
    $('span', button).textContent = counts[button.dataset.filter];
    button.classList.toggle('active', button.dataset.filter === activeFilter);
    button.setAttribute('aria-pressed', button.dataset.filter === activeFilter);
  });
  const list = filteredUsers(),
    shown = pageItems('subscribers', list);
  patchList(
    $('#users-table'),
    shown,
    (u) => u.id,
    renderUserRow,
    (u) => JSON.stringify([u, displayZone, accountAccess?.permissions]),
  );
  shown.forEach((user) => {
    const row = $(`#users-table tr[data-key="${user.id}"]`);
    const meter = $('.meter span', row);
    if (meter) meter.style.width = `${percent(user)}%`;
  });
  $('#users-empty').hidden = users.length !== 0;
  $('#search-empty').hidden = !users.length || list.length !== 0;
  renderPager('subscribers');
  applyAccess();
  updateCountdowns();
}
function renderTraffic() {
  const rows = snapshot.traffic,
    amount = (row) =>
      (chartMode !== 'download' ? row.upload_bytes : 0) + (chartMode !== 'upload' ? row.download_bytes : 0);
  const peak = Math.max(...rows.map(amount), 1),
    step = 10 ** Math.floor(Math.log10(peak)),
    max = Math.ceil(peak / step) * step,
    total = rows.reduce((n, row) => n + amount(row), 0);
  setText('#traffic-total', bytes(total));
  setText('#chart-zone', displayZone);
  $('#traffic-empty').hidden = total > 0;
  $('.chart-plot').hidden = !total;
  $('#chart-scale').hidden = !total;
  const [upper, middle] = $$('#chart-scale span');
  upper.textContent = bytes(max);
  middle.textContent = bytes(max / 2);
  $$('[data-series]').forEach((series) => {
    series.hidden = !total || (chartMode !== 'both' && series.dataset.series !== chartMode);
  });
  $$('[data-chart]').forEach((button) => {
    button.classList.toggle('active', button.dataset.chart === chartMode);
    button.setAttribute('aria-pressed', button.dataset.chart === chartMode);
  });
  patchList(
    $('#traffic-bars'),
    rows,
    (row) => row.day,
    (row) => {
      const day = new Date(`${row.day}T12:00:00Z`),
        label = new Intl.DateTimeFormat(undefined, {
          month: 'short',
          day: 'numeric',
          timeZone: 'UTC',
        }).format(day);
      return `<button class="bar-column ${selectedDay === row.day ? 'selected' : ''}" data-day="${row.day}" title="${esc(label)} · ${bytes(amount(row))}" aria-label="${esc(label)}: ${bytes(amount(row))}" aria-pressed="${selectedDay === row.day}"><span class="bar-space"><span class="bar-fill"><span class="bar-upload"></span><span class="bar-download"></span></span></span><small>${label}</small></button>`;
    },
    (row) => JSON.stringify([row, chartMode, selectedDay]),
  );
  rows.forEach((row) => {
    const node = $(`#traffic-bars [data-key="${row.day}"]`),
      sum = amount(row);
    $('.bar-fill', node).style.height = `${(sum / max) * 100}%`;
    $('.bar-upload', node).style.height =
      `${sum && chartMode !== 'download' ? (row.upload_bytes / sum) * 100 : 0}%`;
    $('.bar-download', node).style.height =
      `${sum && chartMode !== 'upload' ? (row.download_bytes / sum) * 100 : 0}%`;
  });
  $('#traffic-bars').setAttribute(
    'aria-label',
    `Daily ${chartMode === 'both' ? 'combined' : chartMode} accounting over seven days: ${bytes(total)}, timezone ${displayZone}`,
  );
  const selected = rows.find((row) => row.day === selectedDay);
  setText(
    '#chart-selection',
    selected
      ? `${selected.day} · Upload ${bytes(selected.upload_bytes)} · Download ${bytes(selected.download_bytes)} · ${displayZone}`
      : 'Includes traffic from previous quota periods.',
  );
}
function policyEnforcement(spec) {
  if (usesANC(spec)) {
    return `<strong>${esc(spec.anc_policy_name || 'Default ANC policy')}</strong><small>Cisco ISE ANC</small>`;
  }
  const rate = (mode) => `${num(spec[mode + '_download_kbps'] / 1000)} / ${num(spec[mode + '_upload_kbps'] / 1000)} Mbps`;
  return `<span>Normal ${rate('normal')}</span><small>Limited ${rate('limited')}</small>`;
}
function policySchedule(spec) {
  if (spec.period_type === 'custom')
    return `${esc(date(spec.custom_start, spec.timezone))} → ${esc(date(spec.custom_end, spec.timezone))}`;
  const day = {
    monthly: `Day ${spec.monthly_day}`,
    weekly: ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'][spec.weekly_day],
    daily: 'Every day',
  }[spec.period_type];
  return `${day} at ${esc(spec.reset_time.slice(0, 5))}`;
}
function renderPolicies() {
  const query = $('#policy-search').value.trim().toLowerCase(),
    list = policies.filter(({ spec }) =>
      [spec.name, spec.timezone, spec.anc_policy_name].join(' ').toLowerCase().includes(query),
    );
  const count = list.length === policies.length ? num(list.length) : `${num(list.length)} of ${num(policies.length)}`;
  setText('#policy-count', `${count} ${policies.length === 1 ? 'plan' : 'plans'}`);
  const defaultPlan = snapshot.default_plan;
  patchList(
    $('#policy-grid'),
    pageItems('policies', list),
    (policy) => policy.id,
    ({ id, spec, assigned_subscribers }) => {
      const isDefault = defaultPlan?.policy_id === id;
      const status = [isDefault ? 'Default' : '', spec.enabled ? '' : 'Disabled'].filter(Boolean).join(' · ');
      return `<tr role="row">
        <th role="rowheader" scope="row"><strong>${esc(spec.name)}</strong>${status ? `<small>${status}</small>` : ''}</th>
        <td role="cell"><span class="mobile-cell-label" aria-hidden="true">Allowance</span><strong>${bytes(spec.quota_bytes)}</strong><small class="period-label">${esc(spec.period_type)}</small></td>
        <td role="cell"><span class="mobile-cell-label" aria-hidden="true">Enforcement</span>${policyEnforcement(spec)}</td>
        <td role="cell"><span class="mobile-cell-label" aria-hidden="true">Reset schedule</span>${policySchedule(spec)}<small>${esc(spec.timezone)}</small></td>
        <td role="cell" class="numeric"><span class="mobile-cell-label" aria-hidden="true">Subscribers</span>${num(assigned_subscribers)}</td>
        <td role="cell">
          <div class="row-actions">
            <button class="text-button" data-edit="${id}" data-permission="policies.update" aria-label="Edit ${esc(spec.name)}">Edit</button>
            ${isDefault ? '' : `<button class="text-button" data-use-default="${id}" data-permission="${defaultPlan?.configured ? 'default_plan.update' : 'default_plan.create'}">Use as default</button>`}
            <button class="icon-button policy-remove" data-remove-policy="${id}" data-permission="policies.delete"
              title="Remove policy" aria-label="Remove ${esc(spec.name)}">${icon('trash')}</button>
          </div>
        </td>
      </tr>`;
    },
    (policy) => JSON.stringify([policy, defaultPlan?.policy_id, usesANC(policy.spec)]),
  );
  $('#policy-table').hidden = !list.length;
  const empty = $('#policy-empty');
  empty.hidden = Boolean(list.length);
  if (!list.length) {
    const html = policies.length
      ? '<h3>No matching plans</h3><p>Search by plan name, timezone, or ANC policy.</p>'
      : '<h3>No quota plans</h3><p>Add a plan to set a quota and reset schedule for subscribers.</p>';
    if (empty.innerHTML !== html) empty.innerHTML = html;
  }
  renderPager('policies');
  applyAccess();
}
const actionNames = {
  'policy.create': 'Policy created',
  'policy.edit': 'Policy updated',
  'policy.delete': 'Policy removed',
  'user.create': 'Subscriber added',
  'user.discover': 'Subscriber discovered',
  'user.delete': 'Subscriber deleted',
  'user.restore': 'Subscriber restored',
  'assignment.change': 'Assignment changed',
  'assignment.default': 'Default plan assigned',
  'usage.reset': 'Subscriber usage reset',
  'enforcement.retry': 'Enforcement reconciliation requested',
  'mock.accounting': 'Mock accounting submitted',
  'admin.create': 'Administrator created',
  'account.create': 'Account created',
  'account.update': 'Account updated',
  'account.delete': 'Account deleted',
  'assignment.create': 'Assignment created',
  'default_plan.create': 'Default plan created',
  'default_plan.edit': 'Default plan updated',
  'default_plan.delete': 'Default plan removed',
};
const auditCategory = (action) =>
  action.startsWith('policy') || action.startsWith('default_plan')
    ? 'plans'
    : action.startsWith('assignment')
      ? 'assignments'
      : action.startsWith('user')
        ? 'subscribers'
        : action.startsWith('admin') || action.startsWith('account.')
          ? 'security'
          : action.startsWith('enforcement')
            ? 'enforcement'
            : 'usage';
const categoryNames = {
  plans: 'Plans & defaults',
  subscribers: 'Subscribers',
  assignments: 'Assignments',
  usage: 'Usage & resets',
  enforcement: 'Enforcement',
  security: 'Account access',
};
const fieldNames = {
  name: 'Plan name',
  username: 'Username',
  quota_bytes: 'Data allowance',
  normal_download_kbps: 'Normal download',
  normal_upload_kbps: 'Normal upload',
  limited_download_kbps: 'Limited download',
  limited_upload_kbps: 'Limited upload',
  period_type: 'Quota period',
  timezone: 'Policy timezone',
  reset_time: 'Local reset time',
  monthly_day: 'Day of month',
  weekly_day: 'Day of week',
  custom_start: 'Custom start',
  custom_end: 'Custom end',
  repeat_interval_seconds: 'Repeat interval',
  expiry_action: 'Expiry action',
  enabled: 'Enabled',
  application: 'Application timing',
  policy_id: 'Assigned plan',
  policy_name: 'Plan name',
  effective_from: 'Effective from',
  used_bytes: 'Allowance used',
  upload_bytes: 'Upload used',
  download_bytes: 'Download used',
  next_reset: 'Next scheduled reset',
  reason: 'Reason',
  default_status: 'Default plan',
  anc_policy_name: 'ANC policy',
  generation: 'Reconciliation attempt',
  role: 'Account role',
  permissions: 'Assigned permissions',
  credentials_updated: 'Credentials updated',
};
function localDay(value) {
  const parts = formatter(`day:${displayZone}`, {
    timeZone: displayZone,
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).formatToParts(new Date(value));
  const part = (key) => parts.find((p) => p.type === key).value;
  return `${part('year')}-${part('month')}-${part('day')}`;
}
function auditObject(a, value, before) {
  if (!value) return {};
  if (a.action === 'usage.reset')
    return before
      ? { used_bytes: value.used_bytes }
      : { used_bytes: value.used_bytes, reason: value.reason, next_reset: value.next_reset };
  if (value.spec)
    return { ...value.spec, ...(a.action.startsWith('default_plan') ? { default_status: 'Selected' } : {}) };
  if (a.action === 'default_plan.delete' && !before) return { default_status: 'Removed' };
  return Object.fromEntries(
    Object.entries(value).filter(
      ([key]) =>
        ![
          'id',
          'revision',
          'policy_revision',
          'period_id',
          'version_id',
          'reset_id',
          'affected_users',
          'configured',
        ].includes(key) && !/password|token|secret|csrf/i.test(key),
    ),
  );
}
function auditValue(key, value) {
  if (value === null || value === undefined || value === '') return 'Not set';
  if (key === 'permissions')
    return value
      .map(
        (code) => snapshot.account_permission_options.find((option) => option.code === code)?.label || code,
      )
      .join(', ');
  if (key === 'role') return value === 'admin' ? 'Admin' : 'User';
  if (key.endsWith('_bytes')) return bytes(value);
  if (key.endsWith('_kbps')) return `${num(value / 1000)} Mbps`;
  if (key === 'policy_id') return policies.find((p) => p.id === value)?.spec.name || `Policy #${value}`;
  if (key === 'weekly_day')
    return ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'][value];
  if (key === 'reset_time') return String(value).slice(0, 5);
  if (key === 'application') return value === 'immediate' ? 'Immediately' : 'Next period';
  if (key === 'repeat_interval_seconds') return `${num(value)} seconds`;
  if (
    [
      'effective_from',
      'effective_at',
      'custom_start',
      'custom_end',
      'next_reset',
      'starts_at',
      'ends_at',
    ].includes(key)
  )
    return date(value, displayZone, true);
  if (typeof value === 'boolean') return value ? 'Yes' : 'No';
  if (Array.isArray(value))
    return value.map((v) => (typeof v === 'object' ? Object.values(v).join(' · ') : v)).join(', ');
  if (typeof value === 'object')
    return Object.entries(value)
      .map(([k, v]) => `${k.replaceAll('_', ' ')}: ${auditValue(k, v)}`)
      .join(' · ');
  return String(value).replaceAll('_', ' ');
}
function auditChanges(a) {
  const before = auditObject(a, a.before, true),
    after = auditObject(a, a.after, false);
  return [...new Set([...Object.keys(before), ...Object.keys(after)])]
    .filter((key) => JSON.stringify(before[key] ?? null) !== JSON.stringify(after[key] ?? null))
    .map((key) => ({
      key,
      label: fieldNames[key] || key.replaceAll('_', ' '),
      before: auditValue(key, before[key]),
      after: auditValue(key, after[key]),
    }));
}
function renderAudit() {
  const all = snapshot.audit,
    query = $('#audit-search').value.trim().toLowerCase();
  const category = $('#audit-category').value,
    actor = $('#audit-actor').value;
  const actorSelect = $('#audit-actor'),
    actors = [...new Set(all.map((a) => a.actor))].sort();
  if (actorSelect.dataset.values !== JSON.stringify(actors)) {
    actorSelect.replaceChildren(
      new Option('Everyone', 'all'),
      ...actors.map((name) => new Option(name, name)),
    );
    actorSelect.value = actors.includes(actor) ? actor : 'all';
    actorSelect.dataset.values = JSON.stringify(actors);
  }
  const auditDay = $('#audit-date').value;
  setText('#audit-range', `Latest 100 events · ${displayZone}`);
  const rows = all.filter(
    (a) =>
      (category === 'all' || auditCategory(a.action) === category) &&
      (actorSelect.value === 'all' || a.actor === actorSelect.value) &&
      (!auditDay || localDay(a.created_at) === auditDay) &&
      `${a.actor} ${a.action} ${actionNames[a.action] || ''} ${a.entity_label || a.entity} ${a.after?.spec?.name || a.before?.spec?.name || ''} ${a.after?.reason || ''} ${auditChanges(
        a,
      )
        .map((c) => `${c.label} ${c.before} ${c.after}`)
        .join(' ')}`
        .toLowerCase()
        .includes(query),
  );
  setText('#audit-results', `${num(rows.length)} ${rows.length === 1 ? 'change' : 'changes'}`);
  patchList(
    $('#audit-list'),
    pageItems('audit', rows),
    (a) => a.id,
    (a) => {
      const changes = auditChanges(a), category = auditCategory(a.action);
      const affected = a.after?.affected_users;
      const context = affected?.length
        ? `${affected.length} subscriber${affected.length === 1 ? '' : 's'} affected${a.after.application ? ` · ${auditValue('application', a.after.application)}` : ''}`
        : a.action.startsWith('default_plan')
          ? 'Automatic assignment settings'
          : a.after?.reason || '';
      const subject =
        a.after?.username ||
        a.before?.username ||
        a.after?.spec?.name ||
        a.before?.spec?.name ||
        a.entity_label ||
        a.entity;
      return `<article class="audit-item">
        <time datetime="${esc(a.created_at)}">${date(a.created_at, displayZone, true)}</time>
        <div class="audit-content">
          <strong>${esc(actionNames[a.action] || a.action.replaceAll('.', ' '))}</strong>
          <span class="audit-subject">${esc(subject)}</span>
          ${context ? `<p class="audit-context">${esc(context)}</p>` : ''}
          ${changes.length ? `<details class="change-details">
            <summary>View ${changes.length} ${changes.length === 1 ? 'change' : 'changes'}</summary>
            <div class="change-grid">
              <div class="change-grid-heading"><span>Parameter</span><span>Before</span><span>After</span></div>
              ${changes.map((c) => `<div class="change-row"><strong>${esc(c.label)}</strong><span class="old-value">${esc(c.before)}</span><span>${esc(c.after)}</span></div>`).join('')}
            </div>
          </details>` : ''}
        </div>
        <div class="audit-actor"><strong>${esc(a.actor)}</strong><small>${esc(categoryNames[category])}</small></div>
      </article>`;
    },
    (a) => JSON.stringify([a, displayZone, policies.map((p) => [p.id, p.spec.name])]),
  );
  renderPager('audit');
  if (!rows.length)
    $('#audit-list').innerHTML = '<div class="empty-state"><h3>No matching changes</h3><p>Try another category, actor, date, or search term.</p></div>';
}
function renderDefaultPlan() {
  const spec = snapshot.default_plan?.spec;
  const status = spec ? (spec.enabled ? 'Automatic assignment on' : 'Automatic assignment paused') : 'Not configured';
  const actions = spec
    ? `<button class="secondary" data-edit-default data-permission="default_plan.update">Edit default plan</button>
       <button class="text-button danger-text" data-remove-default data-permission="default_plan.delete">Remove default</button>`
    : `<button class="secondary" data-create-default data-permission="default_plan.create">Create default plan</button>`;
  const html = `<header class="default-plan-heading">
    <div><h2>Default quota plan</h2><p>${status}</p></div>
    <div class="row-actions">${actions}</div>
  </header>
  ${spec ? `<dl class="default-plan-values">
    <div><dt>Plan</dt><dd>${esc(spec.name)}</dd></div>
    <div><dt>Allowance</dt><dd>${bytes(spec.quota_bytes)} <small class="period-label inline">· ${esc(spec.period_type)}</small></dd></div>
    <div><dt>Enforcement</dt><dd>${policyEnforcement(spec)}</dd></div>
    <div><dt>Reset schedule</dt><dd>${policySchedule(spec)}<small>${esc(spec.timezone)}</small></dd></div>
  </dl>` : '<p class="default-empty">Choose a plan below to enroll new subscribers automatically.</p>'}`;
  const card = $('#default-plan-card');
  if (card.dataset.signature !== html) {
    card.innerHTML = html;
    card.dataset.signature = html;
  }
  applyAccess();
}
function chooseDefault(policyId = null) {
  const plan = snapshot.default_plan;
  defaultChoice = { policyId, revision: plan.revision, configured: plan.configured };
  setText('#default-choice-title', policyId ? 'Use this plan as the default?' : 'Remove the default plan?');
  setText(
    '#default-choice-description',
    policyId
      ? `New subscribers and unassigned Cisco ISE subscribers will receive ${policies.find((p) => p.id === policyId).spec.name}.`
      : 'Removing the default stops automatic assignment. The policy and existing allowances stay available.',
  );
  setText('#default-choice-confirm', policyId ? 'Set default plan' : 'Remove default');
  $('#default-choice-confirm').classList.toggle('danger-button', !policyId);
  openDialog('#default-choice-dialog');
}
function confirmPolicyRemoval(policyId) {
  policyToRemove = policies.find((policy) => policy.id === policyId);
  if (!policyToRemove || !can('policies.delete')) return;
  const { spec, assigned_subscribers: subscribers } = policyToRemove;
  const blocker = snapshot.default_plan?.policy_id === policyId
    ? 'Choose another default plan or remove the default first.'
    : subscribers > 0 && !can('assignments.update')
      ? 'Removing this policy requires permission to change subscriber assignments.'
      : '';
  const endpointChange = usesANC(spec)
    ? 'The worker will clear ANC assignments managed by this middleware when the device no longer requires them.'
    : 'The worker will restore the normal profile for subscribers whose quota plan ends.';
  setText('#policy-remove-title', blocker ? 'Policy in use' : 'Remove policy?');
  setText('#policy-remove-description', blocker
    ? `“${spec.name}” is in use. ${blocker}`
    : `Remove “${spec.name}” from the library? Current and scheduled assignments for this plan will end. ${endpointChange} Usage and change history will be kept.`);
  setText('#policy-remove-cancel', blocker ? 'Close' : 'Cancel');
  $('#policy-remove-confirm').hidden = Boolean(blocker);
  openDialog('#policy-remove-dialog');
}
function renderAdmins() {
  const accounts = snapshot.admins || [],
    enabledAdmins = accounts.filter((a) => a.role === 'admin' && a.enabled).length;
  patchList(
    $('#admin-list'),
    pageItems('admins', accounts),
    (a) => a.id,
    (a) => `<tr role="row">
      <th role="rowheader" scope="row"><strong>${esc(a.username)}</strong>${a.id === accountAccess.id ? '<small>Your account</small>' : ''}</th>
      <td role="cell"><span class="mobile-cell-label" aria-hidden="true">Role</span>${a.role === 'admin' ? 'Admin' : 'User'}</td>
      <td role="cell"><span class="mobile-cell-label" aria-hidden="true">Permissions</span>${a.role === 'admin' ? 'Full access' : a.permissions.length === 1 ? 'Read only' : `Read + ${a.permissions.length - 1} additional ${a.permissions.length === 2 ? 'permission' : 'permissions'}`}</td>
      <td role="cell"><span class="mobile-cell-label" aria-hidden="true">Sign-in</span>${badge(a.enabled ? 'Enabled' : 'Disabled', a.enabled ? 'neutral' : 'warning')}</td>
      <td role="cell"><div class="row-actions">
        <button class="text-button" data-edit-account="${a.id}" aria-label="Edit account ${esc(a.username)}">Edit</button>
        <button class="text-button danger-text" data-delete-account="${a.id}" aria-label="Delete account ${esc(a.username)}"
          ${a.role === 'admin' && a.enabled && enabledAdmins <= 1 ? 'disabled title="Keep at least one enabled Admin"' : ''}>Delete</button>
      </div></td>
    </tr>`,
    (a) => JSON.stringify([a, accountAccess.id, enabledAdmins]),
  );
  renderPager('admins');
}
function accountRoleFields() {
  const admin = $('#account-role').value === 'admin';
  $('#account-permissions').hidden = admin;
  $('#account-admin-note').hidden = !admin;
}
function openAccount(id = null) {
  if (!isAdmin()) return;
  const form = $('#admin-form'),
    account = snapshot.admins.find((a) => a.id === id);
  form.reset();
  form.account_id.value = account?.id || '';
  form.revision.value = account?.revision || '';
  form.username.value = account?.username || '';
  form.role.value = account?.role || 'user';
  form.enabled.checked = account?.enabled ?? true;
  form.password.required = !account;
  form.confirm_password.required = !account;
  $('#permission-options').innerHTML = snapshot.account_permission_options
    .map(
      (option) =>
        `<label class="permission-choice"><input type="checkbox" name="permission" value="${esc(option.code)}" ${(account?.role === 'user' ? account.permissions : ['read']).includes(option.code) ? 'checked' : ''} ${option.code === 'read' ? 'disabled' : ''}><span>${esc(option.label)}<small>${esc(option.description)}</small></span></label>`,
    )
    .join('');
  setText('#account-dialog-title', account ? 'Edit account' : 'Create account');
  setText('#account-save', account ? 'Save account' : 'Create account');
  setText(
    '#account-password-note',
    account
      ? 'Leave both new password fields empty to keep the existing password.'
      : 'Choose a unique password or passphrase of 12–512 characters.',
  );
  accountRoleFields();
  openDialog('#admin-dialog');
}
function deleteAccount(id) {
  if (!isAdmin()) return;
  const account = snapshot.admins.find((a) => a.id === id),
    form = $('#account-delete-form');
  if (!account) return;
  form.reset();
  form.account_id.value = account.id;
  form.revision.value = account.revision;
  setText('#account-delete-name', `${account.username} · ${account.role === 'admin' ? 'Admin' : 'User'}`);
  openDialog('#account-delete-dialog');
}
function renderWorkers() {
  const labels = {
    ...(snapshot.connected_endpoints.enabled ? { ise_endpoints: 'Endpoint sync' } : {}),
    ingest: 'Accounting ingestion',
    evaluate: 'Quota decisions',
    rollover: 'Period rollover',
    reconcile: 'Enforcement checks',
  };
  const rows = Object.entries(labels).map(([kind, label]) => {
    const jobs = snapshot.status.jobs.filter((j) => j.kind === kind),
      error = snapshot.status.worker_errors.some((e) => e.kind === kind);
    return {
      kind,
      label,
      state: error
        ? 'Needs attention'
        : jobs.some((j) => j.status === 'running')
          ? 'Processing'
          : jobs.length
            ? 'Scheduled'
            : 'Not started',
      error,
    };
  });
  patchList(
    $('#jobs'),
    rows,
    (row) => row.kind,
    (row) =>
      `<div class="job-row"><span>${row.label}</span>${badge(row.state, row.error ? 'danger' : 'neutral')}</div>`,
  );
  setText('#worker-errors', snapshot.status.worker_errors.map((j) => `${labels[j.kind] || j.kind}: ${j.error}`).join('\n'));
}
function updateCountdowns() {
  $$('[data-countdown]').forEach((node) => {
    const value = node.dataset.countdown;
    if (!value) {
      node.textContent = 'No upcoming boundary';
      return;
    }
    const seconds = Math.max(0, Math.floor((new Date(value) - new Date()) / 1000));
    const text =
      seconds === 0
        ? 'Boundary reached · processing'
        : seconds >= 86400
          ? `in ${Math.floor(seconds / 86400)}d ${Math.floor((seconds % 86400) / 3600)}h`
          : seconds >= 3600
            ? `in ${Math.floor(seconds / 3600)}h ${Math.floor((seconds % 3600) / 60)}m`
            : seconds >= 60
              ? `in ${Math.floor(seconds / 60)}m ${seconds % 60}s`
              : `in ${seconds}s`;
    if (node.textContent !== text) node.textContent = text;
  });
}
function updateClock() {
  setText('#display-zone-label', displayZone);
  setText('#table-zone', displayZone);
  if (lastUpdated)
    setText(
      '#last-updated',
      `Updated ${new Intl.DateTimeFormat(undefined, { hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23', timeZone: displayZone }).format(lastUpdated)}`,
    );
  if (snapshot) {
    const seconds = snapshot.status.accounting_poll_seconds;
    const interval = seconds % 60 === 0 ? `${seconds / 60} min` : `${seconds} sec`;
    setText('#accounting-schedule', `Scheduled file or inbox read every ${interval}.`);
    const checkpoint = snapshot.status.checkpoints.find(
      (c) => c.source === snapshot.status.accounting_source,
    );
    const rejected = checkpoint?.rejected_lines;
    const dropped = checkpoint?.dropped_messages;
    const outsideScope = checkpoint?.out_of_scope;
    setText(
      '#checkpoint',
      checkpoint
        ? `Last read · ${date(checkpoint.updated_at)}${rejected ? ` · ${num(rejected)} rejected lines` : ''}${dropped ? ` · ${num(dropped)} incomplete messages dropped` : ''}${outsideScope ? ` · ${num(outsideScope)} out of NAS scope` : ''}`
        : 'No checkpoint yet · start the background worker',
    );
  }
  if ($('#policy-dialog').open)
    setText(
      '#policy-zone-preview',
      `Policy time: ${date(new Date().toISOString(), $('#policy-timezone').value)} · ${zoneOffset($('#policy-timezone').value)}`,
    );
  if ($('#preferences-dialog').open)
    setText('#display-zone-preview', date(new Date().toISOString(), $('#display-timezone').value, true));
  updateCountdowns();
}
function populateZoneSelect(select, query = '', selected = select.value || displayZone) {
  const search = query.trim().toLowerCase(),
    favorites = [
      'UTC',
      'Asia/Yangon',
      'Asia/Bangkok',
      'Asia/Singapore',
      'Asia/Kolkata',
      'Europe/London',
      'America/New_York',
    ];
  const matches = (zone) =>
    !search ||
    zone.toLowerCase().replaceAll('_', ' ').includes(search.replaceAll('_', ' ')) ||
    zoneOffset(zone).toLowerCase().includes(search);
  const list = [...new Set([selected, ...favorites, ...timezones])].filter(
    (zone) => timezones.includes(zone) && (zone === selected || matches(zone)),
  );
  select.replaceChildren(
    ...list.map((zone) => {
      const option = document.createElement('option');
      option.value = zone;
      option.textContent = zoneLabel(zone);
      return option;
    }),
  );
  select.value = selected;
  updateClock();
}
async function loadANCPolicies(select, policy, request) {
  const name = policy?.spec.anc_policy_name || '';
  const existingMapping = Boolean(policy && !name);
  select.replaceChildren(new Option(existingMapping ? 'Keep existing ANC mapping' : 'Select an ISE ANC policy', ''));
  select.required = !existingMapping;
  if (name) select.add(new Option(name, name, false, true));
  setText('#anc-policy-status', 'Loading existing policies from ISE…');
  try {
    const { policies: choices } = await api('/anc-policies');
    if (request !== ancPolicyRequest) return;
    for (const choice of choices)
      if (choice.name !== name) select.add(new Option(choice.name, choice.name));
    if (name && !choices.some((choice) => choice.name === name)) {
      setText('#anc-policy-status', 'The saved policy is unavailable in the current ISE catalog.');
    } else {
      setText('#anc-policy-status', choices.length ? 'Policies from Cisco ISE' : 'No compatible ANC policies found in ISE.');
    }
  } catch (error) {
    if (request === ancPolicyRequest) setText('#anc-policy-status', error.message);
  }
}
const customTimeFields = ['custom_start', 'custom_end'];
function editPolicy(id, purpose = 'policy') {
  policyPurpose = purpose;
  const request = ++ancPolicyRequest;
  const form = $('#policy-form');
  form.reset();
  form.elements.id.value = '';
  form.revision.value = '';
  $('#policy-zone-search').value = '';
  const policy =
    purpose === 'default' && snapshot.default_plan?.configured
      ? {
          id: snapshot.default_plan.policy_id,
          revision: snapshot.default_plan.revision,
          spec: snapshot.default_plan.spec,
        }
      : policies.find((p) => p.id === id);
  const anc = usesANC(policy?.spec);
  $$('[data-policy-rates]', form).forEach((node) => {
    node.hidden = anc;
    const input = $('input', node);
    if (input) input.disabled = anc;
  });
  $('[data-anc-policy]', form).hidden = !anc;
  form.anc_policy_name.disabled = !anc;
  if (anc) void loadANCPolicies(form.anc_policy_name, policy, request);
  if (policy) {
    const spec = policy.spec;
    for (const name of [
      'name',
      'period_type',
      'reset_time',
      'monthly_day',
      'weekly_day',
      'repeat_interval_seconds',
      'expiry_action',
    ])
      form.elements[name].value = spec[name] ?? '';
    form.quota_gb.value = spec.quota_bytes / 1e9;
    for (const name of policyRateFields) {
      const rate = spec[`${name}_kbps`];
      form.elements[name].value = rate != null ? rate / 1000 : '';
    }
    form.enabled.checked = spec.enabled;
    form.elements.id.value = id;
    form.revision.value = policy.revision;
  }
  const zone = policy?.spec.timezone || displayZone;
  populateZoneSelect(form.timezone, '', zone);
  form.dataset.savedTimezone = zone;
  for (const name of customTimeFields) {
    const input = form.elements[name];
    const saved = policy?.spec[name] ?? '';
    input.value = localDateTime(saved, zone);
    input.dataset.savedTimestamp = saved;
    input.dataset.savedLocalTime = input.value;
  }
  setText(
    '#policy-dialog-title',
    purpose === 'default'
      ? policy
        ? 'Edit default quota plan'
        : 'Create default quota plan'
      : policy
        ? 'Edit quota plan'
        : 'Create quota plan',
  );
  setText(
    '#policy-dialog-description',
    purpose === 'default'
      ? 'Set the allowance for automatic enrollment.'
      : anc
        ? 'Set the allowance and select an existing ISE ANC policy.'
        : 'Define an allowance and the speeds that come with it.',
  );
  $('#default-plan-scope').hidden = purpose !== 'default';
  $('#policy-edit-scope').hidden = !policy;
  setText(
    '#policy-enabled-note',
    purpose === 'default'
      ? 'Disabling pauses automatic assignment and restores normal access for subscribers on this plan.'
      : anc ? 'Disabling clears managed ANC restrictions for subscribers on this plan.' : 'Disabling requests the normal speed profile.',
  );
  scheduleFields();
  openDialog('#policy-dialog');
  updateClock();
}
function scheduleFields() {
  const form = $('#policy-form');
  const period = form.period_type.value;
  const custom = period === 'custom';
  $('#monthly-field').hidden = period !== 'monthly';
  $('#weekly-field').hidden = period !== 'weekly';
  $$('[data-custom]').forEach((node) => (node.hidden = !custom));
  $$('[data-calendar]').forEach((node) => (node.hidden = custom));
  for (const name of customTimeFields) form.elements[name].required = custom;
}
function customTimestamp(input, zone) {
  // Keep the exact saved instant when the local time and timezone are unchanged.
  if (input.value === input.dataset.savedLocalTime && zone === input.form.dataset.savedTimezone)
    return input.dataset.savedTimestamp || null;
  return input.value || null;
}
function newUser() {
  $('#user-form').reset();
  const plan = snapshot?.default_plan;
  const note = plan?.spec?.enabled
    ? `The default plan “${plan.spec.name}” will be assigned automatically. Use the exact accounting username.`
    : 'Use the exact username reported by your accounting source.';
  setText('#new-user-plan-note', note);
  openDialog('#user-dialog');
}
function assignUser(id) {
  const user = userById(id);
  if (!user) return;
  if (!policies.length) {
    toast('Create a policy before assigning a subscriber.', true);
    editPolicy(null);
    return;
  }
  const form = $('#assignment-form');
  form.user_id.value = id;
  setText('#assignment-user', user.username);
  form.policy_id.replaceChildren(
    ...policies.map((policy) => {
      const option = document.createElement('option');
      option.value = policy.id;
      option.textContent = policy.spec.name;
      return option;
    }),
  );
  if (user.policy_id) form.policy_id.value = user.policy_id;
  form.enabled.checked = user.policy ? user.enabled : true;
  form.application.value = 'immediate';
  $('option[value="next_period"]', form.application).disabled = !user.policy;
  assignmentPreview();
  openDialog('#assignment-dialog');
}
function assignmentPreview() {
  const policy = policies.find((p) => p.id === Number($('#assignment-form').policy_id.value));
  setText(
    '#assignment-preview',
    policy
      ? `${gb(policy.spec.quota_bytes)} / ${policy.spec.period_type} · ${policy.spec.timezone} · ${usesANC(policy.spec) ? policy.spec.anc_policy_name || "Default ANC policy" : `${policy.spec.normal_download_kbps / 1000}/${policy.spec.normal_upload_kbps / 1000} Mbps normal`}`
      : '',
  );
}
function showMenu(id, anchor) {
  closeMenu();
  menuUserId = Number(id);
  menuAnchor = anchor;
  const user = userById(id),
    menu = $('#subscriber-actions');
  $('[data-action="reset"]', menu).disabled = !user?.period_id;
  $('[data-action="reconcile"]', menu).disabled = !user?.ise;
  applyAccess();
  menu.showPopover();
  const rect = anchor.getBoundingClientRect(),
    height = menu.getBoundingClientRect().height;
  menu.style.left = `${Math.max(10, Math.min(innerWidth - 222, rect.right - 212))}px`;
  menu.style.top = `${rect.bottom + height + 8 < innerHeight ? rect.bottom + 5 : Math.max(10, rect.top - height - 5)}px`;
  $('[role=menuitem]:not(:disabled):not([hidden])', menu)?.focus({ preventScroll: true });
}
function confirmSubscriberDeletion(id) {
  const user = userById(id);
  if (!canDeleteSubscriber(user)) return;
  $('#subscriber-delete-form').subscriber_id.value = user.id;
  setText('#subscriber-delete-name', user.username);
  openDialog('#subscriber-delete-dialog');
}
async function reconcile(id) {
  try {
    await api(`/users/${id}/reconcile`, { method: 'POST' });
    toast('Enforcement reconciliation queued');
    await syncSnapshot();
  } catch (error) {
    toast(error.message, true);
  }
}
function openReset(id) {
  const user = userById(id);
  if (!user?.period_id) {
    toast('An active quota allowance is required to reset usage.', true);
    return;
  }
  resetRequest = { userId: user.id, expected_period_id: user.period_id, request_id: crypto.randomUUID() };
  $('#reset-form').reset();
  setText('#reset-user', user.username);
  $('#reset-summary').innerHTML =
    `<div><strong>${bytes(user.used_bytes)}</strong><small> of ${bytes(user.quota_bytes)} used</small></div>${icon('arrow-right')}<div><strong>0 B</strong><small> fresh allowance</small></div>`;
  openDialog('#reset-dialog');
}
async function showHistory(id) {
  detailUserId = Number(id);
  detailTab = 'usage';
  detailHistory = null;
  for (const key of ['periods', 'resets', 'attempts']) listPages[key] = 1;
  $('#history-content').dataset.view = '';
  renderDetail();
  $('#history-content').innerHTML = '<p class="history-note">Loading subscriber history…</p>';
  openDialog('#subscriber-dialog');
  await loadHistory(detailUserId);
}
function renderDetail() {
  const user = userById(detailUserId);
  if (!user) return;
  setText('#history-title', user.username);
  setText(
    '#detail-policy',
    user.policy
      ? `${user.policy}${user.pending.length ? ' · change scheduled' : ''}`
      : 'No policy assigned',
  );
  const state = user.ise;
  const upload = user.period_active ? user.upload_bytes : user.recorded_upload_bytes;
  const download = user.period_active ? user.download_bytes : user.recorded_download_bytes;
  const usageCaption = user.period_active ? `/ ${bytes(user.quota_bytes)}` : 'Recorded · last 7 days';
  const meter = user.period_active
    ? `<div class="meter ${percent(user) >= 100 ? 'over' : ''}"><span></span></div>`
    : '';
  $('#detail-summary').innerHTML =
    `<div class="detail-usage"><div class="detail-usage-head"><div><strong>${bytes(upload + download)}</strong><small>${usageCaption}</small></div>${state ? badge(state.desired.mode, isLimited(user) ? 'warning' : '') : badge('Unassigned', 'neutral')}</div>${meter}<p><span>↑ ${bytes(upload)} uploaded</span><span>↓ ${bytes(download)} downloaded</span></p></div><div class="detail-keyvals"><div><small>Remaining allowance</small><strong>${user.remaining_bytes !== null ? bytes(user.remaining_bytes) : 'No active allowance'}</strong></div><div><small>Next reset · ${esc(user.timezone || displayZone)}</small><strong>${date(user.next_reset, user.timezone || displayZone)}</strong></div><div><small>Requested profile</small><strong>${esc(requestedProfile(state))}</strong></div><div><small>Confirmed enforcement</small>${state?.confirmed ? badge(`${state.confirmed_adapter === 'mock' ? 'MOCK · ' : ''}${state.confirmed.mode}`, state.confirmed_generation !== state.generation ? 'warning' : 'neutral') : '<strong>Not confirmed</strong>'}<span class="state-note">${state ? esc(state.status) : 'Assign a policy to begin'}</span></div></div>${state?.last_error ? `<p class="detail-error">${esc(state.last_error)}</p>` : ''}`;
  if (meter) $('.meter span', $('#detail-summary')).style.width = `${percent(user)}%`;
  $('#detail-reset').disabled = !user.period_id;
  $('#detail-reconcile').disabled = !state;
  applyAccess();
}
async function loadHistory(id) {
  const revision = ++historyRequest;
  try {
    const data = await api(`/users/${id}/history`);
    if (revision !== historyRequest || id !== detailUserId) return;
    detailHistory = data;
    renderHistory();
  } catch (error) {
    if (revision === historyRequest)
      $('#history-content').innerHTML = `<p class="error">${esc(error.message)}</p>`;
  }
}
function renderHistory() {
  if (!detailHistory) return;
  const data = detailHistory,
    content = $('#history-content');
  $$('[data-detail-tab]').forEach((button) => {
    button.classList.toggle('active', button.dataset.detailTab === detailTab);
    button.setAttribute('aria-pressed', button.dataset.detailTab === detailTab);
  });
  if (
    content.dataset.view !== detailTab ||
    !$(detailTab === 'enforcement' ? '#attempt-list' : '#period-list', content)
  ) {
    content.dataset.view = detailTab;
    content.innerHTML =
      detailTab === 'enforcement'
        ? '<h3>Enforcement attempts</h3><p class="history-note">Requested and confirmed modes remain separate. Mock responses are simulations.</p><div id="attempt-list"></div><div class="list-pagination" data-pagination="attempts"></div>'
        : '<section id="last-ise-session" hidden></section><h3>Usage resets</h3><div id="reset-list"></div><div class="list-pagination" data-pagination="resets"></div><h3>Retained quota periods</h3><p class="history-note">Earlier allowances are preserved. Policy edits can retain overlapping views; these rows are not additive.</p><div id="period-list"></div><div class="list-pagination" data-pagination="periods"></div>';
  }
  if (detailTab === 'enforcement') {
    patchList(
      $('#attempt-list'),
      pageItems(
        'attempts',
        data.attempts.map((a, index) => ({ ...a, entry_key: index })),
      ),
      (a) => a.entry_key,
      (attempt) =>
        `<article class="attempt-card"><div>${badge(attempt.outcome, attempt.outcome === 'failed' ? 'danger' : 'neutral')}<time>${date(attempt.created_at)}</time></div><p>${esc(attempt.adapter.toUpperCase())} · ${esc(attempt.mode)} · generation ${attempt.generation}</p>${attempt.error ? `<p class="error">${esc(attempt.error)}</p>` : ''}</article>`,
      (a) => JSON.stringify([a, displayZone]),
    );
    if (!data.attempts.length)
      $('#attempt-list').innerHTML = '<p class="history-note">No enforcement attempts yet.</p>';
    renderPager('attempts');
  } else {
    const session = data.last_ise_session;
    const report = $('#last-ise-session');
    report.hidden = !session;
    if (session) {
      report.innerHTML = `
        <h3>Last Cisco ISE accounting report</h3>
        <p class="history-note">${esc(session.status)} · ${date(session.observed_at)}</p>
        <div class="detail-keyvals">
          <div><small>IPv4</small><strong>${esc(session.ipv4 || '—')}</strong></div>
          <div><small>IPv6</small><strong>${esc(session.ipv6 || '—')}</strong></div>
          <div><small>Client MAC</small><strong>${esc(session.mac || '—')}</strong></div>
        </div>`;
    }
    patchList(
      $('#reset-list'),
      pageItems('resets', data.resets),
      (r) => r.id,
      (reset) =>
        `<article class="reset-card"><strong>Fresh allowance started</strong><time>${date(reset.effective_at)}</time><p>${esc(reset.actor)} · ${esc(reset.reason)}</p></article>`,
      (r) => JSON.stringify([r, displayZone]),
    );
    if (!data.resets.length)
      $('#reset-list').innerHTML =
        '<p class="history-note">No manual resets. Scheduled allowances renew automatically.</p>';
    renderPager('resets');
    patchList(
      $('#period-list'),
      pageItems('periods', data.periods),
      (p) => p.id,
      (period) =>
        `<article class="period-card"><div><strong>${bytes(period.used_bytes)} <small>/ ${bytes(period.quota_bytes)}</small></strong>${badge(`Policy version ${period.version_id}`, 'neutral')}</div><p><time>${date(period.starts_at)}</time> → <time>${date(period.ends_at)}</time><br>↑ ${bytes(period.upload_bytes)} · ↓ ${bytes(period.download_bytes)}</p></article>`,
      (p) => JSON.stringify([p, displayZone]),
    );
    if (!data.periods.length)
      $('#period-list').innerHTML = '<p class="history-note">No quota periods yet.</p>';
    renderPager('periods');
  }
}
function setTheme(theme) {
  document.documentElement.dataset.theme = theme;
  $('meta[name="theme-color"]').content = getComputedStyle(document.documentElement).backgroundColor;
  storage.set('theme', theme);
  $$('[data-theme-toggle]').forEach((button) => {
    button.innerHTML = icon(theme === 'dark' ? 'sun' : 'moon');
    button.setAttribute('aria-label', `Switch to ${theme === 'dark' ? 'light' : 'dark'} theme`);
  });
}
setTheme(storage.get('theme') || (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'));
formHandler('#login-form', async (form) => {
  const result = await api('/login', {
    method: 'POST',
    body: JSON.stringify({ username: form.username.value, password: form.password.value }),
  });
  csrf = result.csrf;
  form.password.value = '';
  await enterApp();
});
formHandler('#policy-form', async (form) => {
  const values = Object.fromEntries(new FormData(form)),
    custom = values.period_type === 'custom';
  const spec = {
    name: values.name,
    enabled: form.enabled.checked,
    quota_bytes: Math.round(Number(values.quota_gb) * 1e9),
    timezone: values.timezone,
    period_type: values.period_type,
    reset_time: values.reset_time || '00:00',
    monthly_day: Number(values.monthly_day) || 1,
    weekly_day: Number(values.weekly_day) || 0,
    custom_start: custom ? customTimestamp(form.custom_start, values.timezone) : null,
    custom_end: custom ? customTimestamp(form.custom_end, values.timezone) : null,
    repeat_interval_seconds:
      custom && values.repeat_interval_seconds ? Number(values.repeat_interval_seconds) : null,
    expiry_action: custom ? values.expiry_action || null : null,
  };
  if (values.anc_policy_name) spec.anc_policy_name = values.anc_policy_name;
  // Retain existing speed values for deployments with older rate-based contracts.
  if (form.anc_policy_name.disabled || (values.id && policyRateFields.every((name) => form.elements[name].value)))
    for (const name of policyRateFields)
      spec[`${name}_kbps`] = Math.round(Number(form.elements[name].value) * 1000);
  if (policyPurpose === 'default') {
    const editing = Boolean(values.id);
    await api('/default-plan', {
      method: editing ? 'PUT' : 'POST',
      body: JSON.stringify(editing ? { spec, expected_revision: Number(values.revision) } : { spec }),
    });
  } else
    await api(values.id ? `/policies/${values.id}` : '/policies', {
      method: values.id ? 'PUT' : 'POST',
      body: JSON.stringify(values.id ? { spec, expected_revision: Number(values.revision) } : spec),
    });
  $('#policy-dialog').close();
  toast('Policy saved. Your change is recorded in history.');
  await syncSnapshot();
});
formHandler('#user-form', async (form) => {
  const user = await api('/users', {
    method: 'POST',
    body: JSON.stringify({ username: form.username.value }),
  });
  $('#user-dialog').close();
  await syncSnapshot();
  toast(user.default_assigned ? 'Subscriber added with the default quota plan' : 'Subscriber added');
  if (!user.default_assigned && policies.length && can('assignments.update')) assignUser(user.id);
});
formHandler('#subscriber-delete-form', async (form) => {
  await api(`/users/${Number(form.subscriber_id.value)}`, { method: 'DELETE' });
  $('#subscriber-delete-dialog').close();
  toast('Subscriber deleted');
  await syncSnapshot();
  $('#subscriber-search').focus();
});
formHandler('#assignment-form', async (form) => {
  await api(`/users/${form.user_id.value}/assignment`, {
    method: 'PUT',
    body: JSON.stringify({
      policy_id: Number(form.policy_id.value),
      enabled: form.enabled.checked,
      application: form.application.value,
    }),
  });
  $('#assignment-dialog').close();
  toast('Policy assignment saved');
  await syncSnapshot();
});
formHandler('#usage-form', async (form) => {
  await api('/mock/accounting', {
    method: 'POST',
    body: JSON.stringify({
      record_id: form.record_id.value,
      username: form.username.value,
      session_id: form.session_id.value,
      observed_at: new Date().toISOString(),
      kind: 'delta',
      upload: Math.round(Number(form.upload.value) * 1e9),
      download: Math.round(Number(form.download.value) * 1e9),
      unit: 'bytes',
    }),
  });
  $('#usage-dialog').close();
  toast('Mock usage queued. The dashboard will update automatically.');
});
formHandler('#reset-form', async (form) => {
  const request = { ...resetRequest, reason: form.reason.value.trim() };
  if (!request.userId) return;
  const result = await api(`/users/${request.userId}/reset-usage`, {
    method: 'POST',
    body: JSON.stringify({
      expected_period_id: request.expected_period_id,
      request_id: request.request_id,
      reason: request.reason,
    }),
  });
  const index = users.findIndex((u) => u.id === result.user.id);
  if (index >= 0) users[index] = result.user;
  $('#reset-dialog').close();
  resetRequest = null;
  renderMetrics();
  renderUsers();
  if ($('#subscriber-dialog').open) renderDetail();
  toast('Fresh allowance started. Earlier usage is preserved.');
  await syncSnapshot();
});
formHandler('#preferences-form', async () => {
  const zoneChanged = displayZone !== $('#display-timezone').value;
  $$('[data-page-preference]').forEach((input) => {
    const key = input.dataset.pagePreference,
      size = Number(input.value);
    if (size !== pageSizes[key]) savePageSize(key, size);
  });
  renderUsers();
  renderPolicies();
  renderAudit();
  renderAdmins();
  if (detailHistory) renderHistory();
  setTheme($('#appearance-select').value);
  displayZone = $('#display-timezone').value;
  storage.set('timezone', displayZone);
  selectedDay = null;
  $('#preferences-dialog').close();
  if (zoneChanged) {
    disconnectStream();
    try {
      await syncSnapshot();
    } finally {
      connectStream();
    }
  }
  toast('Display preferences saved');
});
formHandler('#default-choice-form', async () => {
  const choice = defaultChoice;
  await api(choice.policyId ? '/default-plan' : `/default-plan?expected_revision=${choice.revision}`, {
    method: choice.policyId ? (choice.configured ? 'PUT' : 'POST') : 'DELETE',
    ...(choice.policyId
      ? {
          body: JSON.stringify({
            policy_id: choice.policyId,
            ...(choice.configured ? { expected_revision: choice.revision } : {}),
          }),
        }
      : {}),
  });
  $('#default-choice-dialog').close();
  toast(
    choice.policyId
      ? 'Default plan saved for automatic enrollment'
      : 'Default removed. Existing subscribers are unchanged.',
  );
  await syncSnapshot();
});
formHandler('#policy-remove-form', async () => {
  const { id, revision } = policyToRemove;
  await api(`/policies/${id}?expected_revision=${revision}`, { method: 'DELETE' });
  $('#policy-remove-dialog').close();
  toast('Policy removed. Check Subscribers for endpoint enforcement status.');
  await syncSnapshot();
  $('#policy-search').focus();
});
formHandler('#admin-form', async (form) => {
  const editing = Boolean(form.account_id.value),
    body = {
      username: form.username.value,
      role: form.role.value,
      enabled: form.enabled.checked,
      permissions:
        form.role.value === 'admin'
          ? ['read']
          : [
              'read',
              ...$$('input[name="permission"]:checked:not(:disabled)', form).map((input) => input.value),
            ],
      current_password: form.current_password.value,
    };
  if (editing) body.expected_revision = Number(form.revision.value);
  if (!editing || form.password.value || form.confirm_password.value) {
    body.password = form.password.value;
    body.confirm_password = form.confirm_password.value;
  }
  const result = await api(editing ? `/accounts/${form.account_id.value}` : '/accounts', {
    method: editing ? 'PUT' : 'POST',
    body: JSON.stringify(body),
  });
  $('#admin-dialog').close();
  if (editing && result.id === accountAccess.id) {
    closeSession();
    $('#login-error').textContent = 'Your account changed. Sign in again to continue.';
    return;
  }
  toast(
    editing
      ? 'Account saved. Its existing sessions have ended.'
      : 'Account created with the selected role and permissions.',
  );
  await syncSnapshot();
});
formHandler('#account-delete-form', async (form) => {
  const id = Number(form.account_id.value);
  await api(`/accounts/${id}`, {
    method: 'DELETE',
    body: JSON.stringify({
      expected_revision: Number(form.revision.value),
      current_password: form.current_password.value,
    }),
  });
  $('#account-delete-dialog').close();
  if (id === accountAccess.id) {
    closeSession();
    $('#login-error').textContent = 'Your account was deleted.';
    return;
  }
  toast('Account deleted. Subscriber usage history is preserved.');
  await syncSnapshot();
});
$('#admin-dialog').addEventListener('close', () => $('#admin-form').reset());
$('#account-delete-dialog').addEventListener('close', () => $('#account-delete-form').reset());
$('#account-role').addEventListener('change', () => {
  if ($('#account-role').value === 'user')
    $$('#permission-options input:not(:disabled)').forEach((input) => (input.checked = false));
  accountRoleFields();
});
$('#new-admin').addEventListener('click', () => openAccount());
$('#policy-form').period_type.addEventListener('change', scheduleFields);
$('#policy-zone-search').addEventListener('input', (event) =>
  populateZoneSelect($('#policy-timezone'), event.target.value),
);
$('#display-zone-search').addEventListener('input', (event) =>
  populateZoneSelect($('#display-timezone'), event.target.value),
);
$('#policy-timezone').addEventListener('change', updateClock);
$('#display-timezone').addEventListener('change', updateClock);
$('#assignment-form').policy_id.addEventListener('change', assignmentPreview);
$('#subscriber-search').addEventListener('input', () => {
  listPages.subscribers = 1;
  renderUsers();
});
$('#subscriber-sort').addEventListener('change', () => {
  listPages.subscribers = 1;
  renderUsers();
});
$('#policy-search').addEventListener('input', () => {
  listPages.policies = 1;
  renderPolicies();
});
$('#audit-search').addEventListener('input', () => {
  listPages.audit = 1;
  renderAudit();
});
$('#audit-category').addEventListener('change', () => {
  listPages.audit = 1;
  renderAudit();
});
$('#audit-actor').addEventListener('change', () => {
  listPages.audit = 1;
  renderAudit();
});
$('#audit-date').addEventListener('change', () => {
  listPages.audit = 1;
  renderAudit();
});
$('#clear-audit-filters').addEventListener('click', () => {
  $('#audit-search').value = '';
  $('#audit-category').value = 'all';
  $('#audit-actor').value = 'all';
  $('#audit-date').value = '';
  listPages.audit = 1;
  renderAudit();
});
$('#clear-filters').addEventListener('click', () => {
  $('#subscriber-search').value = '';
  activeFilter = 'all';
  listPages.subscribers = 1;
  renderUsers();
});
$('#preferences').addEventListener('click', () => {
  $$('[data-page-preference]').forEach((input) => (input.value = pageSizes[input.dataset.pagePreference]));
  $('#display-zone-search').value = '';
  $('#appearance-select').value = document.documentElement.dataset.theme;
  populateZoneSelect($('#display-timezone'), '', displayZone);
  openDialog('#preferences-dialog');
  updateClock();
});
$$('[data-theme-toggle]').forEach((button) => {
  button.addEventListener('click', () => setTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark'));
});
$('#new-policy').addEventListener('click', () => editPolicy(null));
$('#new-user').addEventListener('click', newUser);
$('#empty-add-user').addEventListener('click', newUser);
$('#reconnect').addEventListener('click', connectStream);
$('#mock-usage').addEventListener('click', () => {
  if (!users.length) {
    toast('Add a subscriber before submitting accounting.', true);
    newUser();
    return;
  }
  const form = $('#usage-form');
  form.reset();
  form.username.replaceChildren(
    ...users.map((user) => {
      const option = document.createElement('option');
      option.textContent = user.username;
      return option;
    }),
  );
  form.record_id.value = crypto.randomUUID();
  openDialog('#usage-dialog');
});
$('#detail-assign').addEventListener('click', () => assignUser(detailUserId));
$('#detail-reset').addEventListener('click', () => openReset(detailUserId));
$('#detail-reconcile').addEventListener('click', () => reconcile(detailUserId));
$('#logout').addEventListener('click', async () => {
  try {
    await api('/logout', { method: 'POST' });
    closeSession();
  } catch (error) {
    toast(error.message, true);
  }
});
$('#toggle-password').addEventListener('click', () => {
  const input = $('#login-form').password;
  input.type = input.type === 'password' ? 'text' : 'password';
  $('#toggle-password').setAttribute(
    'aria-label',
    input.type === 'password' ? 'Show password' : 'Hide password',
  );
});
document.addEventListener('click', (event) => {
  const button = event.target.closest('button');
  if (!button) return;
  if (button.classList.contains('close-dialog')) button.closest('dialog').close();
  if (button.dataset.tab) setTab(button.dataset.tab);
  if (button.dataset.editAccount) openAccount(Number(button.dataset.editAccount));
  if (button.dataset.deleteAccount) deleteAccount(Number(button.dataset.deleteAccount));
  if (button.dataset.pageStep) {
    const key = button.dataset.pageList;
    listPages[key] += Number(button.dataset.pageStep);
    renderPagedList(key);
  }
  if (button.dataset.filter) {
    activeFilter = button.dataset.filter;
    listPages.subscribers = 1;
    renderUsers();
  }
  if (button.dataset.chart) {
    chartMode = button.dataset.chart;
    renderTraffic();
  }
  if (button.dataset.day) {
    selectedDay = selectedDay === button.dataset.day ? null : button.dataset.day;
    renderTraffic();
  }
  if (button.dataset.edit) editPolicy(Number(button.dataset.edit));
  if (button.hasAttribute('data-new-policy')) editPolicy(null);
  if (button.hasAttribute('data-create-default')) editPolicy(null, 'default');
  if (button.hasAttribute('data-edit-default')) editPolicy(snapshot.default_plan.policy_id, 'default');
  if (button.hasAttribute('data-remove-default')) chooseDefault();
  if (button.dataset.useDefault) chooseDefault(Number(button.dataset.useDefault));
  if (button.dataset.removePolicy) confirmPolicyRemoval(Number(button.dataset.removePolicy));
  if (button.dataset.detail) showHistory(Number(button.dataset.detail));
  if (button.dataset.menu) showMenu(Number(button.dataset.menu), button);
  if (button.dataset.detailTab) {
    detailTab = button.dataset.detailTab;
    renderHistory();
  }
  if (button.dataset.action) {
    closeMenu();
    (menuAnchor?.isConnected ? menuAnchor : $(`[data-menu="${menuUserId}"]`))?.focus({ preventScroll: true });
    ({ assign: assignUser, history: showHistory, reconcile, reset: openReset, deleteSubscriber: confirmSubscriberDeletion })[button.dataset.action]?.(
      menuUserId,
    );
  }
});
document.addEventListener('input', (event) => {
  if (event.target.matches('[data-page-size],[data-page-jump]')) event.target.setCustomValidity('');
});
document.addEventListener('change', (event) => {
  const input = event.target,
    key = input.dataset.pageSize || input.dataset.pageJump;
  if (!key) return;
  const value = Number(input.value),
    max = input.dataset.pageSize ? 100 : Number(input.max);
  if (!Number.isInteger(value) || value < 1 || value > max) {
    input.setCustomValidity(`Enter a whole number from 1 to ${max}.`);
    input.reportValidity();
    return;
  }
  input.setCustomValidity('');
  if (input.dataset.pageSize) savePageSize(pageLists[key].sizeKey, value);
  else listPages[key] = value;
  renderPagedList(key);
});
document.addEventListener('keydown', (event) => {
  if (event.key === 'Enter' && event.target.matches('[data-page-size],[data-page-jump]')) {
    event.preventDefault();
    event.target.blur();
  }
});
$('#subscriber-actions').addEventListener('keydown', (event) => {
  const items = $$('[role=menuitem]:not(:disabled):not([hidden])', $('#subscriber-actions'));
  const index = items.indexOf(document.activeElement);
  if (['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) {
    event.preventDefault();
    const next =
      event.key === 'Home'
        ? 0
        : event.key === 'End'
          ? items.length - 1
          : (index + (event.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length;
    items[next]?.focus();
  } else if (event.key === 'Escape' || event.key === 'Tab') {
    if (event.key === 'Escape') event.preventDefault();
    closeMenu();
    (menuAnchor?.isConnected ? menuAnchor : $(`[data-menu="${menuUserId}"]`))?.focus({ preventScroll: true });
  }
});
$('#subscriber-dialog').addEventListener('close', () => {
  detailUserId = null;
  historyRequest++;
});
window.addEventListener('popstate', () => setTab(location.hash.slice(1), false));
window.addEventListener('hashchange', () => {
  if (loggedIn) setTab(location.hash.slice(1), false);
});
$('.skip-link').addEventListener('click', (event) => {
  event.preventDefault();
  $('#main-content').focus();
});
window.addEventListener('online', connectStream);
window.addEventListener('offline', () => {
  disconnectStream();
  setConnection('offline');
});
document.addEventListener('visibilitychange', () => {
  if (!loggedIn) return;
  if (document.hidden) {
    disconnectStream();
    setConnection('paused');
  } else connectStream();
});
// Only local clocks/countdowns tick. All server data arrives through EventSource.
setInterval(() => {
  if (loggedIn && !document.hidden) updateClock();
}, 1000);
enterApp().catch((error) => {
  if (error.status !== 401) $('#login-error').textContent = error.message;
});
