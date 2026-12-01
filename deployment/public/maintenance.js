/*
 * Versus update status page. Served by Caddy from /_update/ (and in place of
 * any page while the host maintenance flag is set), independent of the app.
 *
 * Reads only same-origin /_update/status.json and /_update/ready. Never
 * displays error codes or anything beyond the public status fields, and only
 * ever navigates to "/". Pure helpers are exported for node:test.
 */
(function (root, factory) {
  'use strict';
  var api = factory();
  if (typeof module === 'object' && module.exports) {
    module.exports = api;
  } else {
    root.VersusUpdate = api;
    if (root.document) api.boot(root);
  }
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  var STATUS_URL = '/_update/status.json';
  var READY_URL = '/_update/ready';
  var STATUS_PAGE = '/_update/';
  var HOME = '/';

  var INITIAL_DELAY_MS = 2000;
  var MAX_DELAY_MS = 15000;
  var FETCH_TIMEOUT_MS = 8000;
  var STALE_MS = 60 * 1000;
  var PROLONGED_MS = 10 * 60 * 1000;
  // A just-dispatched update may take a moment to replace the previous status.
  var PICKUP_GRACE_MS = 2 * 60 * 1000;
  var MAX_STATUS_BYTES = 4096;

  // Mirrors deployment/protocol.py.
  var PHASES = [
    'accepted', 'preparing', 'building', 'testing', 'quiescing', 'backing_up',
    'replacing', 'starting', 'checking', 'complete', 'failed', 'recovery_required'
  ];
  var TERMINAL = ['complete', 'failed', 'recovery_required'];
  var ERROR_PHASES = ['failed', 'recovery_required'];
  var STEPS = [
    ['accepted', 'Update requested'],
    ['preparing', 'Preparing'],
    ['building', 'Building the new version'],
    ['testing', 'Testing the new version'],
    ['quiescing', 'Pausing the library'],
    ['backing_up', 'Backing up the database'],
    ['replacing', 'Switching to the new version'],
    ['starting', 'Starting the new version'],
    ['checking', 'Checking the new version'],
    ['complete', 'Finished']
  ];
  var STATUS_KEYS = ['operation_id', 'phase', 'started_at', 'updated_at'];
  var UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
  var TIMESTAMP_RE = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})Z$/;
  var ERROR_CODE_RE = /^[a-z][a-z0-9_]{0,63}$/;

  function has(list, value) {
    return list.indexOf(value) !== -1;
  }

  function isOperationId(value) {
    return typeof value === 'string' && UUID_RE.test(value);
  }

  /* Milliseconds since the epoch, or null unless a real UTC protocol timestamp. */
  function parseTimestamp(value) {
    var m = typeof value === 'string' ? TIMESTAMP_RE.exec(value) : null;
    if (!m) return null;
    var parts = m.slice(1).map(Number);
    var ms = Date.UTC(parts[0], parts[1] - 1, parts[2], parts[3], parts[4], parts[5]);
    var d = new Date(ms);
    if (d.getUTCFullYear() !== parts[0] || d.getUTCMonth() !== parts[1] - 1 ||
        d.getUTCDate() !== parts[2] || d.getUTCHours() !== parts[3] ||
        d.getUTCMinutes() !== parts[4] || d.getUTCSeconds() !== parts[5]) {
      return null;
    }
    return ms;
  }

  /*
   * {kind: 'none'} for an empty (idle) file, {kind: 'invalid'} for anything
   * off-contract, else {kind: 'ok', status}. error_code is validated but
   * dropped: it is never shown.
   */
  function parseStatus(text) {
    if (typeof text !== 'string' || text.length > MAX_STATUS_BYTES) return { kind: 'invalid' };
    if (text.trim() === '') return { kind: 'none' };
    var obj;
    try {
      obj = JSON.parse(text);
    } catch (e) {
      return { kind: 'invalid' };
    }
    if (!obj || typeof obj !== 'object' || Array.isArray(obj)) return { kind: 'invalid' };
    var keys = Object.keys(obj).sort();
    var expected = STATUS_KEYS.slice().sort();
    var withError = STATUS_KEYS.concat(['error_code']).sort();
    if (keys.join() !== expected.join() && keys.join() !== withError.join()) return { kind: 'invalid' };
    if (!isOperationId(obj.operation_id) || !has(PHASES, obj.phase)) return { kind: 'invalid' };
    var started = parseTimestamp(obj.started_at);
    var updated = parseTimestamp(obj.updated_at);
    if (started === null || updated === null || updated < started) return { kind: 'invalid' };
    if ('error_code' in obj && (!has(ERROR_PHASES, obj.phase) || typeof obj.error_code !== 'string' ||
        !ERROR_CODE_RE.test(obj.error_code))) {
      return { kind: 'invalid' };
    }
    return {
      kind: 'ok',
      status: { operation_id: obj.operation_id, phase: obj.phase, started: started, updated: updated }
    };
  }

  /* The ?operation= value if it is a canonical lowercase UUID, else null. */
  function operationFromSearch(search) {
    var value;
    try {
      value = new URLSearchParams(search || '').get('operation');
    } catch (e) {
      return null;
    }
    return isOperationId(value) ? value : null;
  }

  function nextDelay(previous, changed) {
    if (changed || !previous) return INITIAL_DELAY_MS;
    return Math.min(previous * 2, MAX_DELAY_MS);
  }

  function formatDuration(ms) {
    var total = Math.max(0, Math.floor(ms / 1000));
    var h = Math.floor(total / 3600);
    var m = Math.floor((total % 3600) / 60);
    var s = total % 60;
    if (h) return h + ' h ' + m + ' min';
    if (m) return m + ' min ' + s + ' s';
    return s + ' s';
  }

  function steps(phase) {
    var current = -1;
    for (var i = 0; i < STEPS.length; i++) {
      if (STEPS[i][0] === phase) current = i;
    }
    return STEPS.map(function (step, i) {
      var state = 'pending';
      if (current !== -1 && i < current) state = 'done';
      if (i === current) state = phase === 'complete' ? 'done' : 'current';
      return { label: step[1], state: state };
    });
  }

  /*
   * Pure view model. input: {bound, fromQuery, sawActive, status, statusKind,
   * now, sinceLoad, networkError, readyFailed, gateOff}. Returns the text to
   * show plus `action`: 'poll' | 'ready' (probe readiness then maybe leave) |
   * 'gate' (check whether the library is back) | 'stop'.
   */
  function describe(input) {
    var st = input.status;
    var view = {
      tone: 'info', title: '', message: '', alerts: [], steps: steps(null),
      elapsed: '', updated: '', libraryLink: false, statusLink: false, action: 'poll'
    };
    if (input.networkError) {
      view.alerts.push({ tone: 'warning', text: 'The NAS is not answering right now. Retrying automatically; this page stays open.' });
    }
    if (!st || st.operation_id !== input.bound) {
      var waiting = input.sinceLoad < PICKUP_GRACE_MS;
      if (st && (!waiting || !has(TERMINAL, st.phase))) {
        view.tone = 'warning';
        view.title = 'This page is for a different update';
        view.message = 'The NAS is reporting another update. Open the current status instead.';
        view.statusLink = true;
        view.action = 'stop';
        if (!has(TERMINAL, st.phase)) view.steps = steps(st.phase);
        return view;
      }
      view.title = 'Waiting for update status';
      view.message = input.statusKind === 'invalid'
        ? 'The update status could not be read yet. Retrying.'
        : 'No update has reported progress yet.';
      if (!waiting) {
        view.alerts.push({ tone: 'warning', text: 'No status has been reported for this update. If the library is available, nothing is running.' });
        view.libraryLink = true;
      }
      return view;
    }

    view.steps = steps(st.phase);
    var phase = st.phase;
    if (has(TERMINAL, phase)) {
      view.elapsed = 'Took ' + formatDuration(st.updated - st.started);
    } else {
      view.elapsed = 'Running for ' + formatDuration(input.now - st.started);
    }
    view.updated = 'Last progress ' + formatDuration(input.now - st.updated) + ' ago';

    if (phase === 'complete') {
      view.tone = 'success';
      view.title = 'Update finished';
      if (!input.fromQuery && !input.sawActive) {
        view.message = 'No update is running. The last update finished.';
        view.libraryLink = true;
        view.action = 'stop';
        return view;
      }
      view.message = 'Waiting for the new version to answer. The library opens automatically.';
      view.action = 'ready';
      if (input.readyFailed && input.now - st.updated > STALE_MS) {
        view.alerts.push({ tone: 'warning', text: 'The new version is taking a while to answer. Still checking.' });
      }
      return view;
    }
    if (phase === 'failed') {
      view.tone = 'error';
      view.title = 'Update did not complete';
      view.message = 'The update stopped. Your administrator can see the details on the NAS.';
      view.alerts.push({ tone: 'error', text: 'Update failed. This page will not reload by itself.' });
      if (input.gateOff === undefined) {
        view.action = 'gate';
      } else {
        view.action = 'stop';
        view.libraryLink = input.gateOff === true;
      }
      return view;
    }
    if (phase === 'recovery_required') {
      view.tone = 'error';
      view.title = 'The update needs attention';
      view.message = 'The NAS could not finish or undo the update by itself. Your administrator needs to check the NAS.';
      view.alerts.push({ tone: 'error', text: 'Recovery is required on the NAS. This page will not reload by itself.' });
      view.action = 'stop';
      return view;
    }

    view.title = 'Versus is updating';
    view.message = has(['accepted', 'preparing', 'building', 'testing'], phase)
      ? 'The new version is being prepared. The library is still available.'
      : 'The library is paused while the new version is installed. This page updates by itself.';
    if (input.now - st.started > PROLONGED_MS) {
      view.alerts.push({ tone: 'warning', text: 'This update is taking longer than usual. Database changes can take a while, so leave the NAS running.' });
    }
    if (input.now - st.updated > STALE_MS) {
      view.alerts.push({ tone: 'warning', text: 'No progress has been reported for ' + formatDuration(input.now - st.updated) + '. The update may still be working.' });
    }
    return view;
  }

  function changeKey(status, kind) {
    return status ? [status.operation_id, status.phase, status.updated].join('|') : kind;
  }

  /*
   * Polling loop. env: {fetch, AbortController, now, setTimeout, clearTimeout,
   * replace, render, search}. One request chain at a time; each request is
   * aborted after FETCH_TIMEOUT_MS.
   */
  function createController(env) {
    var queryOp = operationFromSearch(env.search);
    var s = {
      bound: queryOp, fromQuery: queryOp !== null, sawActive: false, status: null,
      statusKind: 'none', networkError: false, readyFailed: false, gateOff: undefined,
      offset: 0, loadedAt: env.now(), delay: 0, lastKey: null, timer: null,
      inFlight: false, stopped: false
    };

    function serverNow() {
      return env.now() + s.offset;
    }

    async function request(url, options) {
      var ctrl = new env.AbortController();
      var timer = env.setTimeout(function () { ctrl.abort(); }, FETCH_TIMEOUT_MS);
      try {
        var res = await env.fetch(url, Object.assign({
          cache: 'no-store', credentials: 'same-origin', signal: ctrl.signal
        }, options));
        var text = options.method === 'HEAD' ? '' : await res.text();
        var date = res.headers && res.headers.get ? Date.parse(res.headers.get('Date') || '') : NaN;
        if (!isNaN(date)) s.offset = date - env.now();
        return { status: res.status, text: text };
      } finally {
        env.clearTimeout(timer);
      }
    }

    async function fetchStatus() {
      var r = await request(STATUS_URL, { headers: { Accept: 'application/json' } });
      if (r.status === 404) return { kind: 'none' };
      if (r.status !== 200) throw new Error('status unavailable');
      return parseStatus(r.text);
    }

    async function probeReady(op) {
      try {
        var r = await request(READY_URL + '?operation=' + encodeURIComponent(op), {
          headers: { Accept: 'application/json' }
        });
        if (r.status !== 200) return false;
        var body = JSON.parse(r.text);
        return body !== null && typeof body === 'object' && body.ready === true && body.operation_id === op;
      } catch (e) {
        return false;
      }
    }

    // The maintenance gate answers 503; anything else means the library is back.
    async function probeGateOff() {
      try {
        var r = await request(HOME, { method: 'HEAD', redirect: 'manual', headers: { Accept: 'text/html' } });
        return r.status !== 503 && r.status < 500;
      } catch (e) {
        return false;
      }
    }

    function input() {
      return {
        bound: s.bound, fromQuery: s.fromQuery, sawActive: s.sawActive, status: s.status,
        statusKind: s.statusKind, now: serverNow(), sinceLoad: env.now() - s.loadedAt,
        networkError: s.networkError, readyFailed: s.readyFailed, gateOff: s.gateOff
      };
    }

    async function step() {
      var changed = false;
      try {
        var parsed = await fetchStatus();
        s.networkError = false;
        s.statusKind = parsed.kind;
        s.status = parsed.kind === 'ok' ? parsed.status : null;
        if (s.status && !s.bound) s.bound = s.status.operation_id;
        if (s.status && s.status.operation_id === s.bound && !has(TERMINAL, s.status.phase)) s.sawActive = true;
        var key = changeKey(s.status, s.statusKind);
        changed = key !== s.lastKey;
        s.lastKey = key;
      } catch (e) {
        s.networkError = true;
      }

      var view = describe(input());
      if (view.action === 'ready' && !s.networkError) {
        if (await probeReady(s.bound) && await probeGateOff()) {
          s.stopped = true;
          env.replace(HOME);
          return;
        }
        s.readyFailed = true;
      } else if (view.action === 'gate' && !s.networkError) {
        s.gateOff = await probeGateOff();
      }
      view = describe(input());
      env.render(view);
      if (view.action === 'stop') {
        s.stopped = true;
        return;
      }
      s.delay = nextDelay(s.delay, changed && !s.networkError);
      schedule(s.delay);
    }

    function schedule(ms) {
      if (s.stopped || s.timer !== null) return;
      s.timer = env.setTimeout(tick, ms);
    }

    function tick() {
      s.timer = null;
      if (s.inFlight || s.stopped) return;
      s.inFlight = true;
      return step().finally(function () { s.inFlight = false; });
    }

    return {
      start: function () { return tick(); },
      stop: function () {
        s.stopped = true;
        if (s.timer !== null) env.clearTimeout(s.timer);
        s.timer = null;
      },
      state: s
    };
  }

  /* Render with textContent / createElement only. */
  function render(doc, view) {
    function el(id) { return doc.getElementById(id); }
    var main = el('update');
    if (main) main.setAttribute('data-tone', view.tone);
    el('update-title').textContent = view.title;
    el('update-message').textContent = view.message;
    el('update-elapsed').textContent = view.elapsed;
    el('update-updated').textContent = view.updated;

    var alerts = el('update-alerts');
    while (alerts.firstChild) alerts.removeChild(alerts.firstChild);
    view.alerts.forEach(function (alert) {
      var p = doc.createElement('p');
      p.className = 'alert alert-' + alert.tone;
      p.textContent = alert.text;
      alerts.appendChild(p);
    });

    var list = el('update-steps');
    while (list.firstChild) list.removeChild(list.firstChild);
    view.steps.forEach(function (item) {
      var li = doc.createElement('li');
      li.className = 'step step-' + item.state;
      if (item.state === 'current') li.setAttribute('aria-current', 'step');
      var label = doc.createElement('span');
      label.className = 'step-label';
      label.textContent = item.label;
      var hint = doc.createElement('span');
      hint.className = 'visually-hidden';
      hint.textContent = item.state === 'done' ? ' (done)' : item.state === 'current' ? ' (in progress)' : '';
      li.appendChild(label);
      li.appendChild(hint);
      list.appendChild(li);
    });

    el('update-library-link').hidden = !view.libraryLink;
    el('update-status-link').hidden = !view.statusLink;
  }

  function boot(win) {
    function run() {
      var doc = win.document;
      doc.documentElement.classList.add('js');
      var controller = createController({
        fetch: win.fetch.bind(win),
        AbortController: win.AbortController,
        now: function () { return Date.now(); },
        setTimeout: win.setTimeout.bind(win),
        clearTimeout: win.clearTimeout.bind(win),
        replace: function (url) { win.location.replace(url); },
        render: function (view) { render(doc, view); },
        search: win.location.search
      });
      controller.start();
    }
    if (win.document.readyState === 'loading') {
      win.document.addEventListener('DOMContentLoaded', run);
    } else {
      run();
    }
  }

  return {
    STATUS_URL: STATUS_URL, READY_URL: READY_URL, STATUS_PAGE: STATUS_PAGE,
    INITIAL_DELAY_MS: INITIAL_DELAY_MS, MAX_DELAY_MS: MAX_DELAY_MS, FETCH_TIMEOUT_MS: FETCH_TIMEOUT_MS,
    STALE_MS: STALE_MS, PROLONGED_MS: PROLONGED_MS, PICKUP_GRACE_MS: PICKUP_GRACE_MS,
    PHASES: PHASES, isOperationId: isOperationId, parseTimestamp: parseTimestamp,
    parseStatus: parseStatus, operationFromSearch: operationFromSearch, nextDelay: nextDelay,
    formatDuration: formatDuration, steps: steps, describe: describe,
    createController: createController, render: render, boot: boot
  };
});
