'use strict';

/*
 * Courier page.
 *
 * Storage  The tracker service (scraper/server.py) keeps the parcel list in a
 *          database on the server, so every browser and device sees the same
 *          list. The page loads the list from there and sends each change back.
 *          Export/Import CSV in the Storage dialog are for backups and moves.
 *          An old copy left in this browser's localStorage is moved to the
 *          server once, when the server's list is empty.
 * Status   Comes from the same service, which runs the carrier scrapers.
 *          The page talks only to that service.
 */

/* ───────────────────────── constants ───────────────────────── */

const CSV_COLUMNS = [
  'tracking_number', 'label', 'carrier', 'sender', 'destination',
  'status', 'status_label', 'est_delivery', 'last_event', 'last_location',
  'last_event_time', 'last_checked', 'added_at', 'postcode',
];

// Columns that can change after a parcel is added. The server refuses the others (number, added time, postcode).
const EDITABLE_COLUMNS = CSV_COLUMNS.filter(c => !['tracking_number', 'added_at', 'postcode'].includes(c));

const LS_CACHE = 'parcelTracker.csv';   // old browser copy; read once for migration, then removed. Key kept from the old name on purpose.
const STAGE_LABELS = ['Label created', 'In transit', 'Out for delivery', 'Delivered'];
const SERVICE_HELP = 'Start the tracker service with: python scraper/server.py, then open http://127.0.0.1:8765/';

// Normalised statuses from scraper/providers.py -> how a lane looks.
// stage = number of completed progress segments (-1 = problem, no progress shown).
const STATUS_VIEW = {
  unknown:          { stage: 0,  tone: 'muted', label: 'Awaiting carrier data' },
  created:          { stage: 1,  tone: 'info',  label: 'Label created' },
  in_transit:       { stage: 2,  tone: 'info',  label: 'In transit' },
  out_for_delivery: { stage: 3,  tone: 'info',  label: 'Out for delivery' },
  ready_for_pickup: { stage: 3,  tone: 'info',  label: 'Ready for pickup' },
  delivered:        { stage: 4,  tone: 'ok',    label: 'Delivered' },
  attention:        { stage: -1, tone: 'warn',  label: 'Needs attention' },
  exception:        { stage: -1, tone: 'bad',   label: 'Problem' },
};

const TRASH_SVG = `<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor"
  stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
  <path d="M3 6h18"/><path d="M8 6V4h8v2"/><path d="M19 6l-1 14H6L5 6"/><path d="M10 11v6M14 11v6"/></svg>`;

const COPY_SVG = `<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor"
  stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
  <rect x="9" y="9" width="12" height="12" rx="1"/><path d="M5 15H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h10a1 1 0 0 1 1 1v1"/></svg>`;

const PEN_SVG = `<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor"
  stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
  <path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z"/><path d="M14.5 5.5l3 3"/></svg>`;

/* ───────────────────────── state ───────────────────────── */

const state = {
  parcels: [],          // the list, as last loaded from the server (plus changes not yet confirmed)
  carriers: new Map(),  // carrier id -> { id, name, pattern }, from the service
  serviceError: '',     // set when the tracker service cannot be used
  saveError: '',        // set when a change could not be saved to the server
  info: '',             // one-off message for the notice bar (e.g. a list moved from this browser)
  errors: new Map(),    // tracking number -> last error message (not persisted)
  loading: new Set(),   // tracking numbers currently being refreshed
  openHistory: new Set(), // tracking numbers whose history is unfolded (kept across refreshes)
  lastRefresh: null,
};

/* ───────────────────────── pure helpers (unit-testable) ───────────────────────── */

function emptyParcel() {
  const p = {};
  for (const col of CSV_COLUMNS) p[col] = '';
  return p;
}

/** RFC 4180-style parser: quoted fields, escaped quotes, embedded newlines. */
function parseCSV(text) {
  const rows = [];
  let row = [];
  let field = '';
  let inQuotes = false;
  text = text.replace(/^﻿/, '');

  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (inQuotes) {
      if (c === '"') {
        if (text[i + 1] === '"') { field += '"'; i++; } else { inQuotes = false; }
      } else {
        field += c;
      }
    } else if (c === '"') {
      inQuotes = true;
    } else if (c === ',') {
      row.push(field);
      field = '';
    } else if (c === '\r' || c === '\n') {
      if (c === '\r' && text[i + 1] === '\n') i++;
      row.push(field);
      rows.push(row);
      row = [];
      field = '';
    } else {
      field += c;
    }
  }
  if (field !== '' || row.length > 0) {
    row.push(field);
    rows.push(row);
  }
  return rows.filter(r => !(r.length === 1 && r[0] === ''));
}

/** Parse CSV text into parcel objects. Throws if the header has no tracking_number column. */
function csvToParcels(text) {
  const rows = parseCSV(text);
  if (rows.length === 0) return [];
  const header = rows[0].map(h => h.trim().toLowerCase());
  if (!header.includes('tracking_number')) {
    throw new Error('the CSV has no tracking_number column');
  }
  const parcels = rows.slice(1).map(row => {
    const p = emptyParcel();
    for (const col of CSV_COLUMNS) {
      const i = header.indexOf(col);
      if (i >= 0) p[col] = (row[i] ?? '').trim();
    }
    return p;
  });
  // Keep the first occurrence of any duplicated tracking number.
  return parcels.filter((p, i) => p.tracking_number &&
    parcels.findIndex(q => q.tracking_number === p.tracking_number) === i);
}

const csvCell = v => {
  const s = v == null ? '' : String(v);
  return /[",\r\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
};

function parcelsToCSV(parcels) {
  const lines = [CSV_COLUMNS.join(',')];
  for (const p of parcels) lines.push(CSV_COLUMNS.map(col => csvCell(p[col])).join(','));
  return lines.join('\r\n') + '\r\n';
}

/**
 * Copy a service summary onto a parcel. Keeps the previous details when the parcel is not found.
 * status_detail and events are not saved to the CSV: they are refreshed on every lookup.
 */
function applyLookup(p, d) {
  p.carrier = d.carrier || p.carrier;
  p.status = d.status || 'unknown';
  p.status_label = d.status_label || '';
  p.last_checked = d.retrieved_at || new Date().toISOString();
  if (!d.found) return;
  p.est_delivery = d.estimated_delivery || '';
  p.last_event = d.last_event || '';
  p.last_location = d.last_location || '';
  p.last_event_time = d.last_event_time || '';
  p.status_detail = d.status_detail || '';
  p.events = Array.isArray(d.events) ? d.events : [];
  if (!p.sender) p.sender = d.sender || '';           // typed values win over carrier values
  if (!p.destination) p.destination = d.destination || '';
}

/** Link to the carrier's own tracking page for this number, or '' if the service sent no template. */
function trackingUrl(carrier, number) {
  if (!carrier?.tracking_url) return '';
  return carrier.tracking_url.replace('{number}', encodeURIComponent(number));
}

/** How a parcel's status should look. Unknown or old status values still display, as problems-free text. */
function statusView(p) {
  if (!p.status) return { stage: -1, tone: 'muted', label: 'Not checked yet' };
  const view = STATUS_VIEW[p.status];
  if (view) return { ...view, label: p.status_label || view.label };
  return { stage: -1, tone: 'muted', label: p.status_label || p.status };
}

function formatDate(ymd) {
  const m = String(ymd || '').match(/^(\d{4})-(\d{2})-(\d{2})$/);
  if (!m) return ymd || '';
  const d = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  return d.toLocaleDateString([], { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric' });
}

function formatDateTime(iso) {
  const d = iso ? new Date(iso) : null;
  return d && !isNaN(d) ? d.toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }) : '';
}

const clean = v => String(v ?? '').trim();

/* ───────────────────────── browser copy (migration only) ───────────────────────── */

/** The CSV text an older version of this page left in this browser, or ''. */
function readCache() {
  try { return localStorage.getItem(LS_CACHE) || ''; } catch { return ''; }
}

function clearCache() {
  try { localStorage.removeItem(LS_CACHE); } catch { /* storage disabled */ }
}

/* ───────────────────────── tracker service ───────────────────────── */

function describeError(err) {
  if (err instanceof TypeError) return `The tracker service isn't reachable. ${SERVICE_HELP}.`;
  return err?.message || String(err);
}

/** Call the parcel API. Throws an Error whose message is the server's explanation. */
async function api(path, { method = 'GET', body } = {}) {
  const init = { method, cache: 'no-store', headers: {} };
  if (body !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body);
  }
  const res = await fetch(`api/${path}`, init);   // relative: works at / and under /courier/
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `The tracker service answered HTTP ${res.status}`);
  return data;
}

async function loadCarriers() {
  let res;
  try {
    res = await fetch('api/carriers', { cache: 'no-store' });   // relative: works at / and under /courier/
  } catch (err) {
    state.serviceError = describeError(err);
    return false;
  }
  if (!res.ok) {
    state.serviceError = `The tracker service answered HTTP ${res.status}. ${SERVICE_HELP}.`;
    return false;
  }
  const list = await res.json();
  state.carriers = new Map(list.map(c => [c.id, c]));
  state.serviceError = '';
  return true;
}

async function lookupParcel(p) {
  const postcode = p.postcode ? `&postcode=${encodeURIComponent(p.postcode)}` : '';   // empty = no postcode given
  const url = `api/track?carrier=${encodeURIComponent(p.carrier)}&number=${encodeURIComponent(p.tracking_number)}${postcode}`;
  const res = await fetch(url, { cache: 'no-store' });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `Tracker service returned HTTP ${res.status}`);
  return data;
}

/** Refresh the given tracking numbers through the service and save the results. */
async function refreshNumbers(numbers) {
  const targets = state.parcels.filter(p => numbers.includes(p.tracking_number));
  if (!targets.length) return;

  for (const p of targets) state.loading.add(p.tracking_number);
  renderAll();

  const results = await Promise.allSettled(targets.map(lookupParcel));
  const before = targets.map(snapshotColumns);
  let anyOk = false;
  results.forEach((r, i) => {
    const p = targets[i];
    const num = p.tracking_number;
    if (r.status === 'fulfilled') {
      anyOk = true;
      state.errors.delete(num);
      applyLookup(p, r.value);
      if (r.value.warnings?.length) state.errors.set(num, r.value.warnings.join('; '));
      if (!r.value.found) state.errors.set(num, `${r.value.carrier_name || 'The carrier'} has no record of this number yet.`);
    } else {
      state.errors.set(num, describeError(r.reason));
      if (r.reason instanceof TypeError) state.serviceError = describeError(r.reason);
    }
  });
  if (anyOk) {
    state.serviceError = '';
    state.lastRefresh = new Date();
  }
  for (const p of targets) state.loading.delete(p.tracking_number);

  // Save only what this refresh changed, so a rename made in another tab is not overwritten.
  await Promise.all(targets.map((p, i) => {
    const changed = changedColumns(before[i], p);
    return Object.keys(changed).length ? saveParcel(p.tracking_number, changed) : null;
  }));
  renderAll();
}

const allNumbers = () => state.parcels.map(p => p.tracking_number);

/* ───────────────────────── saving to the server ───────────────────────── */

const snapshotColumns = p => Object.fromEntries(EDITABLE_COLUMNS.map(c => [c, p[c] ?? '']));

/** The editable columns of p that differ from an earlier snapshot. */
function changedColumns(before, p) {
  const changed = {};
  for (const c of EDITABLE_COLUMNS) {
    const now = p[c] ?? '';
    if (now !== before[c]) changed[c] = now;
  }
  return changed;
}

/**
 * Save changed columns of one parcel. On failure the message goes to the notice bar;
 * the list on screen keeps the change. Callers re-render.
 */
async function saveParcel(num, fields) {
  try {
    await api(`parcels/${encodeURIComponent(num)}`, { method: 'PATCH', body: fields });
    state.saveError = '';
  } catch (err) {
    state.saveError = `Couldn't save a change to ${num}: ${describeError(err)}`;
  }
}

/** Load the saved list from the server. Returns false if the service could not be reached. */
async function loadParcels() {
  try {
    state.parcels = await api('parcels');
    state.saveError = '';                  // the screen now matches the server again
    return true;
  } catch (err) {
    state.serviceError = describeError(err);
    return false;
  }
}

/**
 * One-time move: a list an older version saved in this browser goes to the server,
 * but only if the server has no parcels yet. Removed from the browser once it has been saved.
 */
async function moveBrowserCopy() {
  if (state.parcels.length) return;
  const text = readCache();
  if (!text.trim()) return;

  let parsed;
  try {
    parsed = csvToParcels(text);
  } catch {
    clearCache();                          // unreadable leftovers: nothing to move
    return;
  }
  if (!parsed.length) { clearCache(); return; }

  try {
    state.parcels = await api('parcels', { method: 'PUT', body: parsed });
  } catch (err) {
    state.saveError = `Couldn't move the parcels saved in this browser to the server: ${describeError(err)}`;
    return;
  }
  clearCache();
  state.info = `Moved ${parsed.length} parcel${parsed.length === 1 ? '' : 's'} saved in this browser to the tracker server.`;
}

function exportCSV() {
  const blob = new Blob([parcelsToCSV(state.parcels)], { type: 'text/csv' });
  const url = URL.createObjectURL(blob);
  const a = h('a', { href: url, download: 'parcels.csv' });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/** Replace the whole saved list with the parcels in a CSV file. */
async function importFile(file) {
  const parsed = csvToParcels(await file.text());   // throws on a bad header
  if (state.parcels.length &&
      !confirm(`Replace the current ${state.parcels.length} parcel(s) with ${parsed.length} from “${file.name}”?`)) {
    return;
  }
  state.parcels = await api('parcels', { method: 'PUT', body: parsed });
  state.errors.clear();
  state.saveError = '';
  renderAll();
}

/* ───────────────────────── parcel actions ───────────────────────── */

function carrierName(id) {
  return state.carriers.get(id)?.name || id || 'Carrier not set';
}

/** The parcel the Add/Edit dialog is editing, or null when it is adding one. */
let editingNumber = null;

async function addParcel() {
  const form = document.getElementById('addForm');
  const data = new FormData(form);
  const err = document.getElementById('addError');
  err.textContent = '';

  const carrier = state.carriers.get(String(data.get('carrier') || ''));
  if (!carrier) {
    err.textContent = `Choose a carrier. ${state.serviceError ? 'The tracker service is not running.' : ''}`.trim();
    return;
  }
  const num = String(data.get('tracking_number') || '').replace(/\s+/g, '');
  if (!new RegExp(carrier.pattern).test(num)) {
    err.textContent = `That doesn't look like a ${carrier.name} tracking number.`;
    return;
  }
  if (state.parcels.some(p => p.tracking_number.toLowerCase() === num.toLowerCase())) {
    err.textContent = 'That tracking number is already in the list.';
    return;
  }
  // Only carriers that use a postcode keep one. Empty means none: the parcel is tracked as before.
  const postcode = carrier.accepts_postcode ? clean(data.get('postcode')) : '';
  if (postcode && !/^\d{4}$/.test(postcode)) {
    err.textContent = 'An Austrian postcode has four digits.';
    return;
  }

  let saved;
  try {
    saved = await api('parcels', {
      method: 'POST',
      body: {
        carrier: carrier.id,
        tracking_number: num,
        label: clean(data.get('label')),
        sender: clean(data.get('sender')),
        destination: clean(data.get('destination')),
        postcode,
      },
    });
  } catch (e) {
    err.textContent = describeError(e);    // the parcel is added only once the server has saved it
    return;
  }
  state.parcels.push(saved);
  form.reset();
  document.getElementById('addDialog').close();
  state.saveError = '';
  renderAll();
  refreshNumbers([num]);
}

async function deleteParcel(num) {
  const p = state.parcels.find(x => x.tracking_number === num);
  if (!p || !confirm(`Remove “${p.label || num}” from the list?`)) return;
  try {
    await api(`parcels/${encodeURIComponent(num)}`, { method: 'DELETE' });
  } catch (err) {
    state.saveError = `Couldn't remove ${p.label || num}: ${describeError(err)}`;
    renderAll();
    return;
  }
  state.parcels = state.parcels.filter(x => x !== p);
  state.errors.delete(num);
  state.loading.delete(num);
  state.openHistory.delete(num);
  state.saveError = '';
  renderAll();
}

/* ───────────────────────── rendering ───────────────────────── */

const $ = id => document.getElementById(id);

/** Tiny DOM builder. Text is always set via textContent, so CSV/service data is never parsed as HTML. */
function h(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k.startsWith('on') && typeof v === 'function') node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? '' : v);
  }
  for (const c of [].concat(children)) {
    if (c == null || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

function trashIcon() {
  const t = document.createElement('template');
  t.innerHTML = TRASH_SVG.trim();
  return t.content.firstElementChild;
}

function copyIcon() {
  const t = document.createElement('template');
  t.innerHTML = COPY_SVG.trim();
  return t.content.firstElementChild;
}

function penIcon() {
  const t = document.createElement('template');
  t.innerHTML = PEN_SVG.trim();
  return t.content.firstElementChild;
}

function progressNode(stage) {
  return h('ol', { class: 'progress', 'aria-label': 'Delivery progress' },
    STAGE_LABELS.map((label, i) => h('li', { class: i < stage ? 'done' : '', title: label })));
}

/** The parcel's name. Click to type; it is saved when the field loses focus or on Enter. Escape undoes the edit. */
function titleInput(p) {
  return h('input', {
    class: 'title-input', type: 'text', maxlength: '80', spellcheck: 'false', autocomplete: 'off',
    value: p.label, placeholder: 'Name this parcel', title: 'Click to rename',
    'aria-label': `Name for parcel ${p.tracking_number}`, 'data-num': p.tracking_number,
    onfocus: e => { e.target.dataset.saved = p.label; },
    oninput: e => { p.label = e.target.value; },          // kept in memory; saved on change
    onkeydown: e => {
      if (e.key === 'Enter') e.target.blur();
      if (e.key === 'Escape') { p.label = e.target.dataset.saved; e.target.value = p.label; e.target.blur(); }
    },
    onchange: e => {
      p.label = clean(e.target.value);
      e.target.value = p.label;
      saveParcel(p.tracking_number, { label: p.label }).then(renderNotice);
    },
  });
}

/**
 * Copy the parcel's tracking number to the clipboard. The button shows "Copied" for a moment.
 * If the browser refuses (no clipboard access), the notice bar says so.
 */
async function copyTrackingNumber(num, btn) {
  try {
    await navigator.clipboard.writeText(num);
    btn.classList.add('copied');
    btn.title = 'Copied';
    setTimeout(() => {
      btn.classList.remove('copied');
      btn.title = `Copy tracking number ${num}`;
    }, 1200);
  } catch {
    state.info = `Could not copy ${num}. Select the number and copy it by hand.`;
    renderAll();
  }
}

/**
 * The carrier's logo, name and the parcel number, as one box that is one link to the carrier's
 * tracking page. Where the carrier takes the number in its URL ({number} in tracking_url), the
 * number goes into the link; otherwise the link opens the carrier's tracking page and the number
 * is shown to be pasted there (the copy button in the actions column copies it).
 */
function carrierNode(p) {
  const carrier = state.carriers.get(p.carrier);
  const name = carrierName(p.carrier);
  const logo = carrier?.icon ? h('img', { class: 'carrier-logo', src: carrier.icon, alt: '' }) : null;
  const text = h('span', { class: 'carrier-text' }, [
    h('span', { class: 'carrier-name' }, name),
    h('span', { class: 'carrier-number mono' }, p.tracking_number),
  ]);
  const href = trackingUrl(carrier, p.tracking_number);
  if (!href) return h('span', { class: 'carrier-card' }, [logo, text]);

  const takesNumber = (carrier.tracking_url || '').includes('{number}');
  const title = takesNumber
    ? `Track ${p.tracking_number} on ${name} (opens in a new tab)`
    : `Open the ${name} tracking page (opens in a new tab). Paste the number ${p.tracking_number} there`;
  return h('a', {
    class: 'carrier-card carrier-link', href, target: '_blank', rel: 'noopener noreferrer', title,
  }, [logo, text, h('span', { class: 'carrier-arrow', 'aria-hidden': 'true' }, '↗')]);
}

/** The row's action buttons: edit, copy the tracking number, delete. */
function actionButtons(p) {
  const num = p.tracking_number;
  const name = p.label || num;
  const pen = h('button', {
    class: 'icon-btn', type: 'button', title: 'Edit parcel',
    'aria-label': `Edit ${name}`,
    onclick: () => openEditDialog(num),
  }, penIcon());
  const copy = h('button', {
    class: 'icon-btn copy-btn', type: 'button', title: `Copy tracking number ${num}`,
    'aria-label': `Copy tracking number ${num}`,
    onclick: e => copyTrackingNumber(num, e.currentTarget),
  }, copyIcon());
  const bin = h('button', {
    class: 'icon-btn', type: 'button', title: 'Delete parcel',
    'aria-label': `Delete ${name}`,
    onclick: () => deleteParcel(num),
  }, trashIcon());
  return [pen, copy, bin];
}

/** The carrier's full event history, newest first, folded away. Shown only when the carrier gave one. */
function historyNode(p) {
  const events = p.events || [];
  if (!events.length) return null;
  const num = p.tracking_number;
  return h('details', {
    class: 'history',
    open: state.openHistory.has(num) || null,
    ontoggle: e => { if (e.target.open) state.openHistory.add(num); else state.openHistory.delete(num); },
  }, [
    h('summary', {}, `History (${events.length})`),
    h('ol', {}, events.map(ev => h('li', {}, [
      h('div', { class: 'event' }, ev.text || '—'),
      h('div', { class: 'event-meta' }, [formatDateTime(ev.time), ev.location].filter(Boolean).join(' · ')),
    ]))),
  ]);
}

function laneNode(p) {
  const num = p.tracking_number;
  const loading = state.loading.has(num);
  const error = state.errors.get(num);
  const view = statusView(p);
  const tone = loading ? 'muted' : view.tone;
  const place = [p.last_location, formatDateTime(p.last_event_time)].filter(Boolean).join(' · ');

  return h('li', { class: 'lane', 'data-tone': tone }, [
    h('div', { class: 'cell cell-parcel', 'data-label': 'Parcel' }, [
      titleInput(p),
      carrierNode(p),
    ]),
    h('div', { class: 'cell cell-status', 'data-label': 'Status' }, [
      h('div', { class: 'badge' }, loading ? 'Checking…' : view.label),
      progressNode(loading ? -1 : view.stage),
      p.last_event ? h('div', { class: 'event' }, p.last_event) : null,
      place ? h('div', { class: 'event-meta' }, place) : null,
      p.status_detail ? h('div', { class: 'detail' }, p.status_detail) : null,
      historyNode(p),
      error ? h('div', { class: 'error' }, error) : null,
    ]),
    h('div', { class: 'cell cell-est', 'data-label': 'Est. delivery' },
      p.status === 'delivered' ? 'Delivered' : (formatDate(p.est_delivery) || '—')),
    h('div', { class: 'cell cell-route', 'data-label': 'Route' }, [
      h('div', {}, [h('span', { class: 'muted' }, 'From '), p.sender || '—']),
      h('div', {}, [h('span', { class: 'muted' }, 'To '), p.destination || '—']),
    ]),
    h('div', { class: 'cell cell-actions' }, actionButtons(p)),
  ]);
}

/**
 * Display order: the most bars first (furthest along the journey), then the soonest expected delivery.
 * Problems (no progress, stage -1) go to the bottom, and parcels with no date go last among equals.
 * Equal parcels keep the saved order. This only changes what is shown, not the saved list.
 */
function compareParcels(a, b) {
  const byProgress = statusView(b).stage - statusView(a).stage;
  if (byProgress) return byProgress;
  // YYYY-MM-DD text sorts correctly as text. '￿' puts a missing date after every real one.
  const ea = a.est_delivery || '￿';
  const eb = b.est_delivery || '￿';
  return ea < eb ? -1 : ea > eb ? 1 : 0;
}

function renderLanes() {
  // A status refresh rebuilds every lane. If a name is being typed, keep focus and caret in it.
  const active = document.activeElement;
  const editing = active?.classList?.contains('title-input') ? active.dataset.num : null;
  const caret = editing ? [active.selectionStart, active.selectionEnd] : null;

  $('lanes').replaceChildren(...[...state.parcels].sort(compareParcels).map(laneNode));

  if (editing) {
    const input = document.querySelector(`.title-input[data-num="${CSS.escape(editing)}"]`);
    if (input) {
      input.focus();
      input.setSelectionRange(...caret);
    }
  }
}

function renderStatus() {
  const n = state.parcels.length;
  $('parcelCount').textContent = n ? `${n} parcel${n === 1 ? '' : 's'}` : '';
  $('emptyState').classList.toggle('hidden', n > 0);
  $('refreshBtn').disabled = n === 0 || state.loading.size > 0;
  // The status bar shows only the problem: when the service cannot be reached.
  $('storageStatus').textContent = state.serviceError ? 'Not connected to the tracker server' : '';
  $('statusbar').hidden = !state.serviceError;

  let refreshText = '';
  if (state.loading.size) refreshText = 'Refreshing…';
  else if (state.lastRefresh) {
    refreshText = `Status refreshed ${state.lastRefresh.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
  } else if (n) refreshText = 'Not refreshed yet';
  $('refreshStatus').textContent = refreshText;
}

function renderNotice() {
  let text = '';
  let label = '';
  let action = null;

  if (location.protocol === 'file:') {
    text = `This page is opened as a file, so tracking and adding parcels won't work. ${SERVICE_HELP}.`;
  } else if (state.serviceError) {
    text = state.serviceError;
    label = 'Retry';
    action = () => run(connect);
  } else if (state.saveError) {
    text = `${state.saveError} Reload to see what the server has.`;
    label = 'Reload';
    action = () => location.reload();
  } else if (state.info) {
    text = state.info;
    label = 'Dismiss';
    action = () => { state.info = ''; renderAll(); };
  }

  $('notice').classList.toggle('hidden', !text);
  $('noticeText').textContent = text;
  const btn = $('noticeAction');
  btn.hidden = !label;
  btn.textContent = label;
  btn.onclick = action;
}

/** Show the selected carrier's example number as the input placeholder. */
function renderNumberPlaceholder() {
  const carrier = state.carriers.get($('carrierSelect').value);
  $('addForm').elements.tracking_number.placeholder = carrier?.example ? `e.g. ${carrier.example}` : 'Tracking number';
}

/** The postcode box is offered only for carriers that can use one. */
function renderPostcodeField() {
  const carrier = state.carriers.get($('carrierSelect').value);
  $('postcodeField').hidden = !carrier?.accepts_postcode;
}

function renderCarrierOptions() {
  const select = $('carrierSelect');
  const previous = select.value;
  const options = [...state.carriers.values()].map(c => h('option', { value: c.id }, c.name));
  select.replaceChildren(...options);
  if (previous && state.carriers.has(previous)) select.value = previous;
  $('addSubmit').disabled = state.carriers.size === 0;
  renderNumberPlaceholder();
  renderPostcodeField();
}

function renderAll() {
  renderStatus();
  renderNotice();
  renderLanes();
}

function openStorage() {
  $('storageDialog').showModal();
}

/**
 * The Add/Edit parcel dialog. With no parcel it adds one. With a parcel it edits that one: the
 * carrier, tracking number and postcode are shown greyed out (the server keeps them fixed), and
 * the nickname, sender and destination can be changed.
 */
function openParcelDialog(p) {
  editingNumber = p ? p.tracking_number : null;
  const editing = Boolean(p);
  $('addError').textContent = '';
  if (state.carriers.size === 0) {
    $('addError').textContent = `The tracker service isn't running. ${SERVICE_HELP}.`;
  }
  renderCarrierOptions();
  fillParcelForm(p);
  renderNumberPlaceholder();
  renderPostcodeField();
  $('addTitleText').textContent = editing ? 'Edit parcel' : 'Add parcel';
  $('addSubmit').textContent = editing ? 'Save' : 'Add parcel';
  $('editHint').hidden = !editing;
  $('addDialog').showModal();
  const form = $('addForm').elements;
  (editing ? form.label : form.tracking_number).focus();
}

function openAddDialog() {
  openParcelDialog(null);
}

function openEditDialog(num) {
  const p = state.parcels.find(x => x.tracking_number === num);
  if (p) openParcelDialog(p);
}

/** Put a parcel's values in the dialog (or clear it, for a new parcel). */
function fillParcelForm(p) {
  const f = $('addForm').elements;
  f.carrier.value = p?.carrier || f.carrier.value;   // a new parcel keeps the carrier chosen last time
  f.tracking_number.value = p?.tracking_number || '';
  f.postcode.value = p?.postcode || '';
  f.label.value = p?.label || '';
  f.sender.value = p?.sender || '';
  f.destination.value = p?.destination || '';
  for (const field of [f.carrier, f.tracking_number, f.postcode]) field.disabled = Boolean(p);
}

/** Save the nickname, sender and destination of the parcel being edited. Only changed fields are sent. */
async function saveEdit() {
  const form = $('addForm');
  const data = new FormData(form);
  const err = $('addError');
  err.textContent = '';

  const p = state.parcels.find(x => x.tracking_number === editingNumber);
  if (!p) {
    err.textContent = 'That parcel is no longer in the list.';
    return;
  }
  const changed = {};
  for (const col of ['label', 'sender', 'destination']) {
    const now = clean(data.get(col));
    if (now !== clean(p[col])) changed[col] = now;
  }
  if (Object.keys(changed).length) {
    try {
      await api(`parcels/${encodeURIComponent(p.tracking_number)}`, { method: 'PATCH', body: changed });
    } catch (e) {
      err.textContent = describeError(e);   // the change stays in the dialog so it can be saved again
      return;
    }
    Object.assign(p, changed);
  }
  editingNumber = null;
  $('addDialog').close();
  state.saveError = '';
  renderAll();
}

/** Run an async UI action; show a message for real errors and ignore user-cancelled pickers. */
async function run(fn) {
  try {
    await fn();
  } catch (err) {
    if (err?.name !== 'AbortError') alert(err?.message || String(err));
  }
}

/* ───────────────────────── startup ───────────────────────── */

/** Connect to the service: carriers, then the saved list, then a status refresh. Also the Retry action. */
async function connect() {
  const carriersOk = await loadCarriers();
  const parcelsOk = await loadParcels();
  renderCarrierOptions();
  if (parcelsOk) await moveBrowserCopy();
  renderAll();

  // Refresh on every page load.
  if (carriersOk && parcelsOk && state.parcels.length) refreshNumbers(allNumbers());
}

async function init() {
  renderAll();
  if (location.protocol === 'file:') return;
  await connect();
}

function bindEvents() {
  $('refreshBtn').addEventListener('click', () => refreshNumbers(allNumbers()));
  $('addBtn').addEventListener('click', openAddDialog);
  $('storageBtn').addEventListener('click', openStorage);

  $('addForm').addEventListener('submit', e => { e.preventDefault(); run(editingNumber ? saveEdit : addParcel); });
  $('carrierSelect').addEventListener('change', () => { renderNumberPlaceholder(); renderPostcodeField(); });

  document.querySelectorAll('[data-close]').forEach(b =>
    b.addEventListener('click', () => b.closest('dialog').close()));

  $('exportBtn').addEventListener('click', exportCSV);
  $('importInput').addEventListener('change', e => {
    const file = e.target.files[0];
    e.target.value = '';
    if (file) run(() => importFile(file));
  });
}

if (typeof document !== 'undefined' && typeof module === 'undefined') {
  bindEvents();
  init();
}

// Exposed for offline tests (Node). Not used by the page itself.
if (typeof module !== 'undefined') {
  module.exports = {
    CSV_COLUMNS, STATUS_VIEW, parseCSV, csvToParcels, parcelsToCSV,
    applyLookup, statusView, emptyParcel, trackingUrl,
  };
}
