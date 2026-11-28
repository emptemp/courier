'use strict';

/*
 * Parcel Tracker page.
 *
 * Storage  The parcel list is a CSV file. In Chromium-based browsers the page
 *          links to a CSV file on disk (File System Access API) and rewrites it
 *          on every change. Everywhere else, and as a fallback, the CSV text is
 *          cached in localStorage and can be exported/imported by hand.
 * Status   Comes from the local tracker service (scraper/server.py), which runs
 *          the carrier scrapers. The page talks only to that service.
 */

/* ───────────────────────── constants ───────────────────────── */

const CSV_COLUMNS = [
  'tracking_number', 'label', 'carrier', 'sender', 'destination',
  'status', 'status_label', 'est_delivery', 'last_event', 'last_location',
  'last_event_time', 'last_checked', 'added_at', 'postcode',
];

const LS_CACHE = 'parcelTracker.csv';
const IDB_NAME = 'parcel-tracker';
const IDB_STORE = 'kv';
const IDB_HANDLE_KEY = 'csvHandle';
const CSV_TYPES = [{ description: 'CSV file', accept: { 'text/csv': ['.csv'] } }];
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

/* ───────────────────────── state ───────────────────────── */

const state = {
  parcels: [],          // in-memory list, mirrors the CSV
  carriers: new Map(),  // carrier id -> { id, name, pattern }, from the service
  serviceError: '',     // set when the tracker service cannot be used
  fileHandle: null,     // FileSystemFileHandle for the linked CSV (Chromium only)
  fileReady: false,     // true when writes to fileHandle are allowed
  fileError: '',        // set when the linked file could not be read or parsed
  saveError: '',        // last write error message
  pendingWrite: false,  // changes made while the file was not writable
  errors: new Map(),    // tracking number -> last error message (not persisted)
  loading: new Set(),   // tracking numbers currently being refreshed
  openHistory: new Set(), // tracking numbers whose history is unfolded (kept across refreshes)
  lastRefresh: null,
};

const storageSupported =
  typeof window !== 'undefined' && 'showOpenFilePicker' in window && 'indexedDB' in window;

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

/* ───────────────────────── browser storage ───────────────────────── */

function cacheText(text) {
  try { localStorage.setItem(LS_CACHE, text); } catch { /* storage disabled */ }
}

function readCache() {
  try { return localStorage.getItem(LS_CACHE) || ''; } catch { return ''; }
}

/* IndexedDB key-value helpers (used to remember the CSV file handle) */

function idbOpen() {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(IDB_NAME, 1);
    req.onupgradeneeded = () => req.result.createObjectStore(IDB_STORE);
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

async function idbRun(mode, fn) {
  const db = await idbOpen();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(IDB_STORE, mode);
    const req = fn(tx.objectStore(IDB_STORE));
    tx.oncomplete = () => { db.close(); resolve(req.result); };
    tx.onerror = () => { db.close(); reject(tx.error); };
    tx.onabort = () => { db.close(); reject(tx.error); };
  });
}

const idbGet = key => idbRun('readonly', s => s.get(key));
const idbSet = (key, value) => idbRun('readwrite', s => s.put(value, key));
const idbDel = key => idbRun('readwrite', s => s.delete(key));

/* ───────────────────────── tracker service ───────────────────────── */

function describeError(err) {
  if (err instanceof TypeError) return `The tracker service isn't reachable. ${SERVICE_HELP}.`;
  return err?.message || String(err);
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

/** Refresh the given tracking numbers through the service and persist the result. */
async function refreshNumbers(numbers) {
  const targets = state.parcels.filter(p => numbers.includes(p.tracking_number));
  if (!targets.length) return;

  for (const p of targets) state.loading.add(p.tracking_number);
  renderAll();

  const results = await Promise.allSettled(targets.map(lookupParcel));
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

  await persist();
  renderAll();
}

const allNumbers = () => state.parcels.map(p => p.tracking_number);

/* ───────────────────────── CSV persistence ───────────────────────── */

let writeQueue = Promise.resolve();

/** Save the current list to the browser cache and, if allowed, to the linked CSV file. */
function persist() {
  const csv = parcelsToCSV(state.parcels);
  cacheText(csv);

  if (!state.fileHandle || state.fileError) return writeQueue;   // never touch a file we could not parse
  if (!state.fileReady) { state.pendingWrite = true; return writeQueue; }

  writeQueue = writeQueue.then(async () => {
    try {
      const w = await state.fileHandle.createWritable();
      await w.write(csv);
      await w.close();
      state.pendingWrite = false;
      state.saveError = '';
    } catch (err) {
      state.fileReady = false;
      state.pendingWrite = true;
      state.saveError = err?.message || String(err);
    }
    renderAll();
  });
  return writeQueue;
}

/** Replace the in-memory list from CSV text, or record why it could not be used. */
function applyFileText(text) {
  try {
    state.parcels = csvToParcels(text);
    state.fileReady = true;
    state.fileError = '';
    state.saveError = '';
    cacheText(parcelsToCSV(state.parcels));
  } catch (err) {
    state.fileReady = false;
    state.fileError = `${state.fileHandle?.name || 'The CSV file'} couldn't be read: ${err.message}`;
  }
}

async function readFromFile() {
  try {
    const file = await state.fileHandle.getFile();
    applyFileText(await file.text());
  } catch (err) {
    state.fileReady = false;
    state.fileError = `${state.fileHandle.name} couldn't be read: ${err.message}`;
  }
}

async function ensureWritable(handle) {
  if ((await handle.queryPermission({ mode: 'readwrite' })) === 'granted') return true;
  return (await handle.requestPermission({ mode: 'readwrite' })) === 'granted';
}

async function linkHandle(handle, isNew) {
  if (!(await ensureWritable(handle))) throw new Error('Write permission was not granted.');
  state.fileHandle = handle;
  state.fileReady = true;
  state.fileError = '';
  state.saveError = '';
  state.pendingWrite = false;
  await idbSet(IDB_HANDLE_KEY, handle);

  if (isNew) {
    await persist();                       // write the current list into the new file
  } else {
    const text = await (await handle.getFile()).text();
    if (text.trim()) applyFileText(text);
    else await persist();                  // empty file: fill it with the current list
  }
  renderAll();
}

async function linkExisting() {
  const [handle] = await window.showOpenFilePicker({ types: CSV_TYPES, multiple: false });
  if (!handle) return;
  if (state.parcels.length &&
      !confirm(`Replace the ${state.parcels.length} parcel(s) in this browser with the contents of “${handle.name}”?`)) {
    return;
  }
  await linkHandle(handle, false);
}

async function createNewFile() {
  const handle = await window.showSaveFilePicker({ suggestedName: 'parcels.csv', types: CSV_TYPES });
  if (handle) await linkHandle(handle, true);
}

async function reconnect() {
  if (!state.fileHandle) return;
  if (!(await ensureWritable(state.fileHandle))) throw new Error('Write permission was not granted.');
  state.saveError = '';
  if (state.pendingWrite && !state.fileError) {
    state.fileReady = true;                // our in-memory list is newer than the file
    await persist();
  } else {
    await readFromFile();
  }
  renderAll();
}

async function unlinkFile() {
  if (!confirm('Stop saving to this CSV file? The list stays in this browser.')) return;
  try { await idbDel(IDB_HANDLE_KEY); } catch { /* ignore */ }
  Object.assign(state, { fileHandle: null, fileReady: false, fileError: '', saveError: '', pendingWrite: false });
  renderAll();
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

async function importFile(file) {
  const parsed = csvToParcels(await file.text());   // throws on a bad header
  if (state.parcels.length &&
      !confirm(`Replace the current ${state.parcels.length} parcel(s) with ${parsed.length} from “${file.name}”?`)) {
    return;
  }
  state.parcels = parsed;
  state.errors.clear();
  await persist();
  renderAll();
}

/* ───────────────────────── parcel actions ───────────────────────── */

function carrierName(id) {
  return state.carriers.get(id)?.name || id || 'Carrier not set';
}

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

  const p = emptyParcel();
  Object.assign(p, {
    tracking_number: num,
    carrier: carrier.id,
    label: clean(data.get('label')),
    sender: clean(data.get('sender')),
    destination: clean(data.get('destination')),
    postcode,
    added_at: new Date().toISOString(),
  });
  state.parcels.push(p);
  form.reset();
  document.getElementById('addDialog').close();
  persist();
  renderAll();
  refreshNumbers([num]);
}

function deleteParcel(num) {
  const p = state.parcels.find(x => x.tracking_number === num);
  if (!p || !confirm(`Remove “${p.label || num}” from the list?`)) return;
  state.parcels = state.parcels.filter(x => x !== p);
  state.errors.delete(num);
  state.loading.delete(num);
  state.openHistory.delete(num);
  persist();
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
      persist();
    },
  });
}

/** The carrier name. Opens the carrier's tracking page in a new tab when the service gave us a link. */
function carrierNode(p) {
  const name = carrierName(p.carrier);
  const href = trackingUrl(state.carriers.get(p.carrier), p.tracking_number);
  if (!href) return h('span', { class: 'pill' }, name);
  return h('a', {
    class: 'pill pill-link', href, target: '_blank', rel: 'noopener noreferrer',
    title: `Open ${name} tracking in a new tab`,
  }, [name, h('span', { 'aria-hidden': 'true' }, ' ↗')]);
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
      h('div', { class: 'mono' }, num),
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
    h('div', { class: 'cell cell-actions' },
      h('button', {
        class: 'icon-btn', type: 'button', title: 'Delete parcel',
        'aria-label': `Delete ${p.label || num}`,
        onclick: () => deleteParcel(num),
      }, trashIcon())),
  ]);
}

function renderLanes() {
  // A status refresh rebuilds every lane. If a name is being typed, keep focus and caret in it.
  const active = document.activeElement;
  const editing = active?.classList?.contains('title-input') ? active.dataset.num : null;
  const caret = editing ? [active.selectionStart, active.selectionEnd] : null;

  $('lanes').replaceChildren(...state.parcels.map(laneNode));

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
  $('storageStatus').textContent =
    state.fileHandle && state.fileReady ? `Saved to ${state.fileHandle.name}` : 'Stored in this browser';

  let refreshText = '';
  if (state.loading.size) refreshText = 'Refreshing…';
  else if (state.lastRefresh) {
    refreshText = `Status refreshed ${state.lastRefresh.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
  } else if (n) refreshText = 'Not refreshed yet';
  $('refreshStatus').textContent = refreshText;
}

function renderNotice() {
  const name = state.fileHandle?.name || 'the CSV file';
  let text = '';
  let label = '';
  let action = null;

  if (location.protocol === 'file:') {
    text = `This page is opened as a file, so tracking and adding parcels won't work. ${SERVICE_HELP}.`;
    label = '';
  } else if (state.serviceError) {
    text = state.serviceError;
    label = 'Retry';
    action = () => run(retryService);
  } else if (state.fileError) {
    text = `${state.fileError}. Changes are not written to that file until you link a valid CSV.`;
    label = 'Storage';
    action = openStorage;
  } else if (state.fileHandle && !state.fileReady) {
    text = state.saveError
      ? `Couldn't save to ${name}: ${state.saveError}.`
      : `Allow access to ${name} so changes can be saved to it.`;
    label = 'Reconnect';
    action = () => run(reconnect);
  } else if (!storageSupported) {
    text = "This browser can't write CSV files directly, so changes stay in this browser. Use Storage → Export CSV to keep a copy.";
    label = 'Storage';
    action = openStorage;
  } else if (!state.fileHandle) {
    text = 'No CSV file is linked, so changes stay in this browser only.';
    label = 'Link CSV';
    action = openStorage;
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
  const linked = !!state.fileHandle;
  const name = state.fileHandle?.name;
  let info;
  if (linked && state.fileReady) {
    info = `Saving to “${name}”. Every change is written to that file.`;
  } else if (linked) {
    info = `“${name}” is linked, but changes are not being written to it right now. ` +
      (state.fileError || 'Reconnect to allow writing.');
  } else if (!storageSupported) {
    info = "This browser can't write files directly. Changes are kept in this browser; use Export CSV to save a copy.";
  } else {
    info = 'No CSV file is linked. Changes are kept in this browser until you link a CSV file.';
  }
  $('storageInfo').textContent = info;
  $('openCsvBtn').hidden = !storageSupported;
  $('newCsvBtn').hidden = !storageSupported;
  $('reconnectBtn').hidden = !(linked && !state.fileReady);
  $('unlinkBtn').hidden = !linked;
  $('storageDialog').showModal();
}

function openAddDialog() {
  $('addError').textContent = '';
  if (state.carriers.size === 0) {
    $('addError').textContent = `The tracker service isn't running. ${SERVICE_HELP}.`;
  }
  renderCarrierOptions();
  $('addDialog').showModal();
  $('addForm').elements.tracking_number.focus();
}

/** Run an async UI action; show a message for real errors and ignore user-cancelled pickers. */
async function run(fn) {
  try {
    await fn();
  } catch (err) {
    if (err?.name !== 'AbortError') alert(err?.message || String(err));
  }
}

async function retryService() {
  if (await loadCarriers()) {
    renderCarrierOptions();
    renderAll();
    if (state.parcels.length) await refreshNumbers(allNumbers());
  } else {
    renderAll();
  }
}

/* ───────────────────────── startup ───────────────────────── */

function loadCache() {
  try { state.parcels = csvToParcels(readCache()); } catch { state.parcels = []; }
}

async function init() {
  loadCache();

  if (storageSupported) {
    try {
      state.fileHandle = (await idbGet(IDB_HANDLE_KEY)) || null;
      // Permission survives a reload only as "prompt", so we read the file only if already granted.
      if (state.fileHandle &&
          (await state.fileHandle.queryPermission({ mode: 'readwrite' })) === 'granted') {
        await readFromFile();
      }
    } catch (err) {
      console.warn('Could not restore the linked CSV file:', err);
    }
  }

  renderAll();
  if (location.protocol === 'file:') return;

  const serviceUp = await loadCarriers();
  renderCarrierOptions();
  renderAll();

  // Refresh on every page load.
  if (serviceUp && state.parcels.length) refreshNumbers(allNumbers());
}

function bindEvents() {
  $('refreshBtn').addEventListener('click', () => refreshNumbers(allNumbers()));
  $('addBtn').addEventListener('click', openAddDialog);
  $('storageBtn').addEventListener('click', openStorage);

  $('addForm').addEventListener('submit', e => { e.preventDefault(); run(addParcel); });
  $('carrierSelect').addEventListener('change', () => { renderNumberPlaceholder(); renderPostcodeField(); });

  document.querySelectorAll('[data-close]').forEach(b =>
    b.addEventListener('click', () => b.closest('dialog').close()));

  $('openCsvBtn').addEventListener('click', () => run(linkExisting));
  $('newCsvBtn').addEventListener('click', () => run(createNewFile));
  $('reconnectBtn').addEventListener('click', () => run(reconnect));
  $('unlinkBtn').addEventListener('click', () => run(unlinkFile));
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
