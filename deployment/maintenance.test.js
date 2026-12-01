'use strict';
// Run: node --test deployment/
// No dependencies; the controller runs against stubbed fetch/timers/DOM.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const page = require('./public/maintenance.js');

const PUBLIC = path.join(__dirname, 'public');
const OP = '0f8c2a52-3b6e-4d7a-9c1e-5a4b3c2d1e0f';
const OTHER = '11111111-2222-4333-8444-555555555555';
const T0 = Date.UTC(2026, 11, 1, 12, 0, 0);

function iso(ms) {
  return new Date(ms).toISOString().replace(/\.\d{3}Z$/, 'Z');
}

function statusText(phase, opts = {}) {
  const obj = {
    operation_id: opts.op || OP,
    phase,
    started_at: iso(opts.started || T0),
    updated_at: iso(opts.updated || opts.started || T0),
  };
  if (opts.error_code) obj.error_code = opts.error_code;
  return JSON.stringify(obj);
}

function response(status, text = '', date) {
  return {
    status,
    headers: { get: (name) => (name === 'Date' && date !== undefined ? new Date(date).toUTCString() : null) },
    text: async () => text,
  };
}

// Fake environment: routes fetches through `handler`, timers are manual.
function makeEnv({ search = '', handler, clock = T0 } = {}) {
  const env = {
    calls: [],
    timers: [],
    replaced: [],
    views: [],
    inFlight: 0,
    maxInFlight: 0,
    clock,
    search,
    now: () => env.clock,
    setTimeout(fn, ms) {
      const t = { fn, ms, cleared: false };
      env.timers.push(t);
      return t;
    },
    clearTimeout(t) {
      if (t) t.cleared = true;
    },
    AbortController,
    async fetch(url, options) {
      env.calls.push({ url, options });
      env.inFlight += 1;
      env.maxInFlight = Math.max(env.maxInFlight, env.inFlight);
      try {
        return await handler(url, options, env);
      } finally {
        env.inFlight -= 1;
      }
    },
    replace: (url) => env.replaced.push(url),
    render: (view) => env.views.push(view),
  };
  return env;
}

// The pending poll timer (fetch timeouts are always cleared once a request settles).
function pollTimers(env) {
  return env.timers.filter((t) => !t.cleared);
}

async function advance(env, controller, ms) {
  env.clock += ms;
  const pending = pollTimers(env);
  assert.equal(pending.length, 1, 'exactly one poll scheduled');
  pending[0].cleared = true;
  await pending[0].fn();
}

function lastView(env) {
  return env.views[env.views.length - 1];
}

test('parseStatus accepts only the public contract', () => {
  assert.deepEqual(page.parseStatus(''), { kind: 'none' });
  assert.deepEqual(page.parseStatus('  \n'), { kind: 'none' });
  const ok = page.parseStatus(statusText('building', { updated: T0 + 5000 }));
  assert.equal(ok.kind, 'ok');
  assert.deepEqual(ok.status, { operation_id: OP, phase: 'building', started: T0, updated: T0 + 5000 });
  // error_code is validated but never exposed to the view.
  const failed = page.parseStatus(statusText('failed', { error_code: 'tests_failed' }));
  assert.equal(failed.kind, 'ok');
  assert.equal('error_code' in failed.status, false);

  const bad = [
    '{', '[]', 'null', '"x"',
    statusText('building').replace('}', ',"path":"/volume1"}'),
    statusText('nope'),
    statusText('building', { op: OP.toUpperCase() }),
    statusText('building', { op: '{' + OP + '}' }),
    statusText('building', { error_code: 'x' }),
    statusText('failed', { error_code: 'Bad Code' }),
    statusText('building', { started: T0 + 1000, updated: T0 }),
    statusText('building').replace(iso(T0), '2026-02-30T00:00:00Z'),
    statusText('building').replace(iso(T0), '2026-12-01T12:00:00+00:00'),
    'x'.repeat(5000),
  ];
  for (const text of bad) assert.equal(page.parseStatus(text).kind, 'invalid', text.slice(0, 80));
});

test('operation query must be a canonical lowercase UUID', () => {
  assert.equal(page.operationFromSearch('?operation=' + OP), OP);
  assert.equal(page.operationFromSearch('?operation=' + OP.toUpperCase()), null);
  assert.equal(page.operationFromSearch('?operation=' + OP.replace(/-/g, '')), null);
  assert.equal(page.operationFromSearch('?operation=../../x'), null);
  assert.equal(page.operationFromSearch(''), null);
});

test('backoff starts at 2s, doubles and caps at 15s', () => {
  assert.equal(page.nextDelay(0, false), 2000);
  assert.equal(page.nextDelay(2000, false), 4000);
  assert.equal(page.nextDelay(8000, false), 15000);
  assert.equal(page.nextDelay(15000, false), 15000);
  assert.equal(page.nextDelay(15000, true), 2000);
});

test('steps map phases without percentages', () => {
  const s = page.steps('backing_up');
  assert.equal(s.length, 10);
  assert.deepEqual(s.slice(0, 6).map((x) => x.state), ['done', 'done', 'done', 'done', 'done', 'current']);
  assert.ok(s.slice(6).every((x) => x.state === 'pending'));
  assert.ok(page.steps('complete').every((x) => x.state === 'done'));
  for (const x of s) assert.doesNotMatch(x.label, /%|\d/);
});

function base(status, extra = {}) {
  return Object.assign({
    bound: OP, fromQuery: true, sawActive: true, status, statusKind: status ? 'ok' : 'none',
    now: T0 + 30000, sinceLoad: 30000, networkError: false, readyFailed: false, gateOff: undefined,
  }, extra);
}

function st(phase, opts = {}) {
  return { operation_id: opts.op || OP, phase, started: opts.started || T0, updated: opts.updated || T0 };
}

test('describe: progress, prolonged and stale warnings never cancel', () => {
  let v = page.describe(base(st('building', { updated: T0 + 20000 })));
  assert.equal(v.action, 'poll');
  assert.equal(v.alerts.length, 0);
  assert.match(v.elapsed, /^Running for 30 s$/);
  assert.match(v.updated, /^Last progress 10 s ago$/);

  v = page.describe(base(st('backing_up', { updated: T0 + 11 * 60000 - 5000 }), { now: T0 + 11 * 60000 }));
  assert.equal(v.action, 'poll');
  assert.equal(v.alerts.length, 1);
  assert.match(v.alerts[0].text, /longer than usual/);
  assert.doesNotMatch(v.alerts[0].text, /cancel/i);

  v = page.describe(base(st('replacing', { updated: T0 }), { now: T0 + 61000 }));
  assert.ok(v.alerts.some((a) => /No progress has been reported for 1 min 1 s/.test(a.text)));
});

test('describe: failure and recovery are generic and do not reload', () => {
  let v = page.describe(base(st('failed')));
  assert.equal(v.action, 'gate');
  assert.equal(v.libraryLink, false);
  v = page.describe(base(st('failed'), { gateOff: true }));
  assert.equal(v.action, 'stop');
  assert.equal(v.libraryLink, true);
  v = page.describe(base(st('failed'), { gateOff: false }));
  assert.equal(v.libraryLink, false);

  v = page.describe(base(st('recovery_required')));
  assert.equal(v.action, 'stop');
  assert.equal(v.libraryLink, false);
  assert.equal(v.tone, 'error');
});

test('describe: other operation is obsolete after grace, waits before', () => {
  let v = page.describe(base(st('complete', { op: OTHER })));
  assert.equal(v.action, 'poll');
  v = page.describe(base(st('complete', { op: OTHER }), { sinceLoad: page.PICKUP_GRACE_MS + 1 }));
  assert.equal(v.action, 'stop');
  assert.equal(v.statusLink, true);
  v = page.describe(base(st('building', { op: OTHER })));
  assert.equal(v.action, 'stop');
});

test('describe: idle complete without an observed run does not redirect', () => {
  const v = page.describe(base(st('complete'), { fromQuery: false, sawActive: false }));
  assert.equal(v.action, 'stop');
  assert.equal(v.libraryLink, true);
});

test('controller: completion needs same-op readiness and a lifted gate', async () => {
  let phase = 'building';
  let ready = { status: 503, body: '{"ready":false}' };
  let gate = 503;
  const env = makeEnv({
    search: '?operation=' + OP,
    handler: async (url, options, e) => {
      if (url === page.STATUS_URL) {
        return response(200, statusText(phase, { started: T0 - 60000, updated: e.clock - 1000 }), e.clock);
      }
      if (url === page.READY_URL + '?operation=' + OP) return response(ready.status, ready.body);
      if (url === '/') {
        assert.equal(options.method, 'HEAD');
        assert.equal(options.redirect, 'manual');
        return response(gate);
      }
      throw new Error('unexpected ' + url);
    },
  });
  const c = page.createController(env);
  await c.start();
  assert.equal(lastView(env).title, 'Versus is updating');
  assert.equal(pollTimers(env)[0].ms, 2000);

  phase = 'complete';
  await advance(env, c, 2000);
  assert.deepEqual(env.replaced, []);

  ready = { status: 200, body: JSON.stringify({ ready: true, operation_id: OTHER }) };
  await advance(env, c, 2000);
  assert.deepEqual(env.replaced, [], 'readiness for another operation is ignored');

  ready = { status: 200, body: JSON.stringify({ ready: true, operation_id: OP }) };
  await advance(env, c, 4000);
  assert.deepEqual(env.replaced, [], 'gate still on: no reload loop');

  gate = 200;
  await advance(env, c, 8000);
  assert.deepEqual(env.replaced, ['/']);
  assert.equal(pollTimers(env).length, 0);
  for (const call of env.calls) {
    assert.ok(call.url.startsWith('/'), 'same-origin only');
    assert.equal(call.options.cache, 'no-store');
    assert.ok(call.options.signal, 'every request is abortable');
  }
  assert.equal(env.maxInFlight, 1);
});

test('controller: binds the first operation seen when no query is given', async () => {
  const env = makeEnv({
    handler: async (url, o, e) => response(200, statusText('quiescing', { updated: e.clock })),
  });
  const c = page.createController(env);
  await c.start();
  assert.equal(c.state.bound, OP);
  assert.equal(lastView(env).steps[4].state, 'current');
});

test('controller: network errors keep the page and back off to 15s', async () => {
  let fail = true;
  const env = makeEnv({
    search: '?operation=' + OP,
    handler: async (url, o, e) => {
      if (fail) throw new TypeError('network');
      return response(200, statusText('building', { updated: e.clock }));
    },
  });
  const c = page.createController(env);
  await c.start();
  const delays = [];
  for (let i = 0; i < 5; i++) {
    delays.push(pollTimers(env)[0].ms);
    await advance(env, c, pollTimers(env)[0].ms);
  }
  assert.deepEqual(delays, [2000, 4000, 8000, 15000, 15000]);
  assert.ok(lastView(env).alerts.some((a) => /not answering/.test(a.text)));
  assert.deepEqual(env.replaced, []);
  fail = false;
  await advance(env, c, 15000);
  assert.equal(pollTimers(env)[0].ms, 2000);
  assert.equal(lastView(env).alerts.length, 0);
});

test('controller: missing status file and HTTP errors never reload', async () => {
  let code = 404;
  const env = makeEnv({ handler: async () => response(code, '{"error":"status_unavailable"}') });
  const c = page.createController(env);
  await c.start();
  assert.equal(lastView(env).title, 'Waiting for update status');
  code = 503;
  await advance(env, c, 2000);
  assert.ok(lastView(env).alerts.length >= 1);
  env.clock += page.PICKUP_GRACE_MS;
  code = 404;
  await advance(env, c, 0);
  assert.ok(lastView(env).libraryLink);
  assert.deepEqual(env.replaced, []);
});

test('controller: a hung request is aborted by the timeout', async () => {
  const env = makeEnv({
    handler: (url, options) => new Promise((resolve, reject) => {
      options.signal.addEventListener('abort', () => reject(new Error('aborted')));
    }),
  });
  const c = page.createController(env);
  const run = c.start();
  // A second tick while the first is in flight must not start another fetch.
  await c.start();
  const timeout = env.timers.find((t) => t.ms === page.FETCH_TIMEOUT_MS);
  assert.ok(timeout);
  timeout.fn();
  await run;
  assert.equal(env.calls.length, 1);
  assert.ok(lastView(env).alerts.some((a) => /not answering/.test(a.text)));
});

test('controller: failed update shows library link only when the gate is gone', async () => {
  const env = makeEnv({
    search: '?operation=' + OP,
    handler: async (url) => {
      if (url === page.STATUS_URL) return response(200, statusText('failed', { error_code: 'build_failed' }));
      if (url === '/') return response(302);
      throw new Error('unexpected ' + url);
    },
  });
  const c = page.createController(env);
  await c.start();
  const v = lastView(env);
  assert.equal(v.libraryLink, true);
  assert.equal(pollTimers(env).length, 0, 'stops polling, no reload');
  assert.deepEqual(env.replaced, []);
  assert.doesNotMatch(JSON.stringify(v), /build_failed/);
});

// Minimal DOM for render(): enough to prove textContent-only output.
function fakeDocument(ids) {
  const nodes = {};
  function make(tag) {
    const node = {
      tagName: tag, children: [], attributes: {}, hidden: false, className: '', textContent: '',
      get firstChild() { return this.children[0] || null; },
      appendChild(c) { this.children.push(c); return c; },
      removeChild(c) { this.children.splice(this.children.indexOf(c), 1); return c; },
      setAttribute(k, v) { this.attributes[k] = String(v); },
    };
    Object.defineProperty(node, 'innerHTML', { set() { throw new Error('innerHTML used'); } });
    return node;
  }
  for (const id of ids) nodes[id] = make('div');
  return { getElementById: (id) => nodes[id] || null, createElement: make, nodes };
}

test('render writes text only and toggles links', () => {
  const html = fs.readFileSync(path.join(PUBLIC, 'maintenance.html'), 'utf8');
  const ids = [...html.matchAll(/id="([^"]+)"/g)].map((m) => m[1]);
  const doc = fakeDocument(ids);
  const view = page.describe(base(st('failed'), { gateOff: true }));
  view.alerts.push({ tone: 'error', text: '<img src=x>' });
  page.render(doc, view);
  assert.equal(doc.nodes['update'].attributes['data-tone'], 'error');
  assert.equal(doc.nodes['update-title'].textContent, 'Update did not complete');
  assert.equal(doc.nodes['update-alerts'].children.at(-1).textContent, '<img src=x>');
  assert.equal(doc.nodes['update-library-link'].hidden, false);
  assert.equal(doc.nodes['update-status-link'].hidden, true);
  assert.equal(doc.nodes['update-steps'].children.length, 10);
});

test('static assets: no inline script/handlers, no unsafe sinks, no remote or private refs', () => {
  const html = fs.readFileSync(path.join(PUBLIC, 'maintenance.html'), 'utf8');
  const js = fs.readFileSync(path.join(PUBLIC, 'maintenance.js'), 'utf8');
  const css = fs.readFileSync(path.join(PUBLIC, 'maintenance.css'), 'utf8');
  assert.deepEqual(fs.readdirSync(PUBLIC).sort(), ['maintenance.css', 'maintenance.html', 'maintenance.js']);
  assert.doesNotMatch(html, /\son[a-z]+\s*=/i);
  assert.deepEqual([...html.matchAll(/<script\b[^>]*>/g)].map((m) => m[0]), ['<script src="/_update/maintenance.js" defer>']);
  assert.doesNotMatch(html, /<script[^>]*>[^<]+<\/script>/);
  assert.doesNotMatch(html + css, /<style|style="/);
  assert.match(html, /href="\/_update\/maintenance\.css"/);
  for (const text of [html, js, css]) {
    assert.doesNotMatch(text, /https?:\/\//);
    assert.doesNotMatch(text, /\/srv\/|\/volume1|\/run\/versus|target\.json|admission\.lock|password|token|secret/i);
  }
  assert.doesNotMatch(js, /innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(|new Function|localStorage|sessionStorage/);
  assert.doesNotMatch(js, /error_code\s*\]|\.error_code(?!\s*!==|\s*\))/);
  assert.match(css, /prefers-color-scheme: dark/);
});
