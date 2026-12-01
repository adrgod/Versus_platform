"""
Integration tests for the real Caddyfile routes. Skipped unless ``caddy`` is on
PATH. Run with ``python -m unittest deployment.test_gateway``.

The original Caddyfile is adapted with only these substitutions: the site
address becomes plain HTTP on 127.0.0.1 and a random port (no certificates,
no trust store), the two /srv/versus-update roots become a temporary directory
and ``app:8000`` becomes a fake upstream on 127.0.0.1. Everything runs in a
temporary HOME and is stopped and deleted afterwards. Docker, TLS, the Compose
mounts and the real app are not exercised.

For a manual browser check: ``python -m deployment.test_gateway serve PORT``
serves the same setup until interrupted. On the control port printed at start,
``/__harness/mode/<ok|unavailable>``, ``/__harness/down`` (stop the fake app),
``/__harness/maintenance/<on|off>`` and
``/__harness/status/<phase>`` switch the fake app, gate and status file.
"""

import http.client
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CADDYFILE = os.path.join(ROOT, 'Caddyfile')
CADDYFILE_LOCAL = os.path.join(ROOT, 'Caddyfile.local')
PUBLIC = os.path.join(ROOT, 'deployment', 'public')
CADDY = shutil.which('caddy')

OP = '3f2504e0-4f89-41d3-9a0c-0305e82c3301'
SITE = 'https://{$MUSIC_HOST} {'
ASSETS_ROOT = '/srv/versus-update/assets'
STATE_ROOT = '/srv/versus-update/state'
UPSTREAM = 'reverse_proxy app:8000 {'


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def isolated_config(source, port, assets, state, upstream_port):
    """The original routes with only the address, roots and upstream replaced."""
    with open(source, encoding='utf-8') as f:
        text = f.read()
    expected = {SITE: 1, UPSTREAM: 1}
    for needle, count in expected.items():
        if text.count(needle) != count:
            raise AssertionError('unexpected %r count in %s' % (needle, source))
    if ASSETS_ROOT not in text or STATE_ROOT not in text:
        raise AssertionError('roots missing in %s' % source)
    text = text.replace(SITE, 'http://127.0.0.1:%d {' % port)
    text = text.replace(ASSETS_ROOT, assets).replace(STATE_ROOT, state)
    text = text.replace(UPSTREAM, 'reverse_proxy 127.0.0.1:%d {' % upstream_port)
    # Plain-HTTP site: drop the local-CA directive (Caddyfile.local only).
    text = re.sub(r'(?m)^\s*tls internal\s*$', '', text)
    return text


class FakeApp:
    """Stand-in for the app: echoes request headers, can answer 503 or go away."""

    def __init__(self, port=0):
        self.mode = 'ok'
        self.ready_operation = None
        self.seen = []
        app = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, body, ctype='application/json'):
                data = body.encode('utf-8')
                self.send_response(code)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                if self.command != 'HEAD':
                    self.wfile.write(data)

            def _handle(self):
                app.seen.append((self.command, self.path, dict(self.headers.items())))
                if app.mode == 'unavailable':
                    return self._send(503, '{"error":"app_unavailable"}')
                if self.path.startswith('/_update/ready'):
                    op = app.ready_operation
                    if op is None:
                        return self._send(503, '{"ready":false}')
                    return self._send(200, json.dumps({'ready': True, 'operation_id': op}))
                self._send(200, '<!DOCTYPE html><html><body><h1>Library</h1></body></html>',
                           'text/html; charset=utf-8')

            do_GET = do_HEAD = do_POST = _handle

        self.server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class Gateway:
    """Caddy running the isolated config in a temporary directory."""

    def __init__(self, source, upstream_port, port=None):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix='versus-gw-'))
        self.assets = os.path.join(self.tmp, 'assets')
        self.state = os.path.join(self.tmp, 'state')
        shutil.copytree(PUBLIC, self.assets)
        os.mkdir(self.state)
        # Private state files that must never be served.
        for name, body in (('target.json', '{"operation_id":"%s","commit":"%s"}' % (OP, 'a' * 40)),
                           ('admission.lock', ''), ('.gitkeep', '')):
            with open(os.path.join(self.state, name), 'w') as f:
                f.write(body)
        self.port = port or free_port()
        self.config = os.path.join(self.tmp, 'Caddyfile')
        with open(self.config, 'w', encoding='utf-8') as f:
            f.write(isolated_config(source, self.port, self.assets, self.state, upstream_port))
        home = os.path.join(self.tmp, 'home')
        os.mkdir(home)
        env = {'PATH': os.environ.get('PATH', ''), 'HOME': home,
               'XDG_DATA_HOME': os.path.join(home, 'data'),
               'XDG_CONFIG_HOME': os.path.join(home, 'config')}
        self.log = open(os.path.join(self.tmp, 'caddy.log'), 'wb')
        self.proc = subprocess.Popen(
            [CADDY, 'run', '--config', self.config, '--adapter', 'caddyfile'],
            cwd=self.tmp, env=env, stdout=self.log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 15
        while True:
            if self.proc.poll() is not None:
                self.stop()
                raise RuntimeError('caddy exited: %s' % self.read_log())
            try:
                with socket.create_connection(('127.0.0.1', self.port), timeout=0.2):
                    break
            except OSError:
                if time.monotonic() > deadline:
                    self.stop()
                    raise RuntimeError('caddy did not start')
                time.sleep(0.05)

    def read_log(self):
        with open(os.path.join(self.tmp, 'caddy.log'), 'rb') as f:
            return f.read().decode('utf-8', 'replace')[-2000:]

    def set_status(self, phase):
        with open(os.path.join(self.state, 'status.json'), 'w') as f:
            json.dump({'operation_id': OP, 'phase': phase, 'started_at': '2026-12-01T12:00:00Z',
                       'updated_at': '2026-12-01T12:05:00Z'}, f)

    def maintenance(self, on):
        path = os.path.join(self.state, 'maintenance')
        if on:
            open(path, 'w').close()
        elif os.path.exists(path):
            os.remove(path)

    def request(self, method, path, headers=None, body=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            res = conn.getresponse()
            return res.status, {k.lower(): v for k, v in res.getheaders()}, res.read().decode('utf-8')
        finally:
            conn.close()

    def stop(self):
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.log.close()
        shutil.rmtree(self.tmp, True)


HTML = {'Accept': 'text/html,application/xhtml+xml'}
JSON = {'Accept': 'application/json'}


@unittest.skipUnless(CADDY, 'caddy is not installed')
class ValidateTests(unittest.TestCase):
    def test_original_caddyfiles_validate(self):
        for path in (CADDYFILE, CADDYFILE_LOCAL):
            with self.subTest(path=os.path.basename(path)):
                env = dict(os.environ, MUSIC_HOST='music.example.test')
                res = subprocess.run([CADDY, 'adapt', '--config', path, '--adapter', 'caddyfile',
                                      '--validate'], capture_output=True, text=True, env=env)
                self.assertEqual(res.returncode, 0, res.stderr)

    def test_local_differs_only_by_tls_internal(self):
        def strip(path):
            with open(path, encoding='utf-8') as f:
                lines = [l for l in f.read().splitlines()
                         if l.strip() != 'tls internal' and not l.startswith('#')]
            return lines
        self.assertEqual(strip(CADDYFILE), strip(CADDYFILE_LOCAL))


@unittest.skipUnless(CADDY, 'caddy is not installed')
class GatewayTests(unittest.TestCase):
    SOURCE = CADDYFILE

    def setUp(self):
        self.app = FakeApp()
        self.addCleanup(self.app.stop)
        self.gw = Gateway(self.SOURCE, self.app.port)
        self.addCleanup(self.gw.stop)

    def assert_maintenance_page(self, status, headers, body):
        self.assertEqual(status, 503)
        self.assertIn('<title>Versus is updating</title>', body)
        self.assertEqual(headers.get('cache-control'), 'no-store')
        self.assertEqual(headers.get('retry-after'), '30')
        self.assertIn("default-src 'none'", headers.get('content-security-policy', ''))
        self.assertTrue(headers.get('content-type', '').startswith('text/html'))

    def test_proxy_overrides_forwarding_headers(self):
        status, headers, body = self.gw.request('GET', '/', {
            'X-Forwarded-For': '203.0.113.9', 'X-Forwarded-Proto': 'https',
            'X-Real-IP': '203.0.113.9', 'Forwarded': 'for=203.0.113.9'})
        self.assertEqual(status, 200)
        self.assertIn('Library', body)
        self.assertNotIn('server', headers)
        seen = {k.lower(): v for k, v in self.app.seen[-1][2].items()}
        self.assertEqual(seen['x-forwarded-for'], '127.0.0.1')
        self.assertEqual(seen['x-forwarded-proto'], 'http')
        self.assertNotIn('x-real-ip', seen)
        self.assertNotIn('forwarded', seen)

    def test_status_page_and_assets(self):
        for path, ctype, marker in (('/_update', 'text/html', 'update-title'),
                                    ('/_update/', 'text/html', 'update-title'),
                                    ('/_update/maintenance.css', 'text/css', '{'),
                                    ('/_update/maintenance.js', 'javascript', 'READY_URL')):
            with self.subTest(path=path):
                status, headers, body = self.gw.request('GET', path)
                self.assertEqual(status, 200)
                self.assertIn(ctype, headers['content-type'])
                self.assertIn(marker, body)
                self.assertEqual(headers['cache-control'], 'no-store')
                self.assertEqual(headers['x-content-type-options'], 'nosniff')
                self.assertIn("frame-ancestors 'none'", headers['content-security-policy'])
        self.assertEqual(self.app.seen, [])

    def test_status_json(self):
        status, headers, body = self.gw.request('GET', '/_update/status.json')
        self.assertEqual((status, json.loads(body)), (404, {'error': 'status_unavailable'}))
        self.gw.set_status('building')
        status, headers, body = self.gw.request('GET', '/_update/status.json')
        self.assertEqual(status, 200)
        self.assertEqual(headers['content-type'], 'application/json')
        self.assertEqual(headers['cache-control'], 'no-store')
        self.assertEqual(json.loads(body)['phase'], 'building')

    def test_private_and_unknown_names_are_not_served(self):
        for path in ('/_update/target.json', '/_update/admission.lock', '/_update/maintenance',
                     '/_update/.gitkeep', '/_update/maintenance.html', '/_update/state/',
                     '/_update/assets/'):
            with self.subTest(path=path):
                status, headers, body = self.gw.request('GET', path)
                self.assertEqual(status, 404)
                self.assertEqual(json.loads(body), {'error': 'not_found'})
                self.assertNotIn('commit', body)
        self.assertEqual(self.app.seen, [])

    def test_encoded_traversal_leaves_update_area_without_reading_state(self):
        # Caddy normalises these to /target.json, outside /_update: they go to
        # the app like any other app URL and never reach the state root.
        for path in ('/_update/%2e%2e/target.json', '/_update/..%2ftarget.json'):
            with self.subTest(path=path):
                status, headers, body = self.gw.request('GET', path)
                self.assertNotIn('commit', body)
                self.assertNotIn(OP, body)
                self.assertEqual(self.app.seen[-1][1], path)

    def test_update_area_rejects_writes(self):
        for method, path in (('POST', '/_update/'), ('PUT', '/_update/status.json'),
                             ('DELETE', '/_update/maintenance.js'), ('POST', '/_update/ready')):
            with self.subTest(method=method, path=path):
                status, headers, body = self.gw.request(method, path, body='x')
                self.assertEqual(status, 405)
                self.assertEqual(headers['allow'], 'GET, HEAD')
                self.assertEqual(json.loads(body), {'error': 'method_not_allowed'})
        self.assertEqual(self.app.seen, [])

    def test_maintenance_on_and_off(self):
        self.gw.maintenance(True)
        self.assert_maintenance_page(*self.gw.request('GET', '/', HTML))
        self.assert_maintenance_page(*self.gw.request('GET', '/library/42', HTML))
        status, headers, body = self.gw.request('POST', '/api/x', JSON, '{}')
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body), {'error': 'maintenance', 'status_url': '/_update/'})
        status, headers, _ = self.gw.request('HEAD', '/', HTML)
        self.assertEqual(status, 503)
        # The status area and the readiness probe stay reachable.
        self.assertEqual(self.gw.request('GET', '/_update/')[0], 200)
        self.app.ready_operation = OP
        status, _, body = self.gw.request('GET', '/_update/ready?operation=' + OP, JSON)
        self.assertEqual((status, json.loads(body)['operation_id']), (200, OP))
        self.assertEqual([p for _, p, _ in self.app.seen], ['/_update/ready?operation=' + OP])
        self.gw.maintenance(False)
        self.assertEqual(self.gw.request('GET', '/', HTML)[0], 200)
        self.assertEqual(self.gw.request('POST', '/api/x', JSON, '{}')[0], 200)

    def test_app_503_navigation_gets_page_api_keeps_error(self):
        self.app.mode = 'unavailable'
        self.assert_maintenance_page(*self.gw.request('GET', '/', HTML))
        status, headers, body = self.gw.request('GET', '/api/x', JSON)
        self.assertEqual((status, json.loads(body)), (503, {'error': 'app_unavailable'}))
        status, headers, body = self.gw.request('POST', '/', HTML, 'x')
        self.assertEqual((status, json.loads(body)), (503, {'error': 'app_unavailable'}))
        # Readiness is never swapped for the HTML page.
        status, headers, body = self.gw.request('GET', '/_update/ready?operation=' + OP, HTML)
        self.assertEqual((status, json.loads(body)), (503, {'error': 'app_unavailable'}))

    def test_app_unreachable_fallbacks(self):
        self.app.stop()
        self.app.stop = lambda: None   # already stopped; cleanup is a no-op
        self.assert_maintenance_page(*self.gw.request('GET', '/', HTML))
        status, headers, body = self.gw.request('GET', '/api/x', JSON)
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body), {'error': 'unavailable', 'status_url': '/_update/'})
        self.assertEqual(headers['retry-after'], '30')
        status, headers, body = self.gw.request('GET', '/_update/ready?operation=' + OP, HTML)
        self.assertEqual((status, json.loads(body)), (503, {'ready': False}))
        self.assertEqual(headers['content-type'], 'application/json')
        self.assertEqual(self.gw.request('GET', '/_update/')[0], 200)

    def test_completed_update_probe_sequence(self):
        """The requests maintenance.js makes before redirecting to /."""
        self.gw.set_status('checking')
        self.gw.maintenance(True)
        self.assertEqual(self.gw.request('HEAD', '/', HTML)[0], 503)
        self.gw.set_status('complete')
        self.app.ready_operation = OP
        status, _, body = self.gw.request('GET', '/_update/ready?operation=' + OP, JSON)
        self.assertEqual(json.loads(body), {'ready': True, 'operation_id': OP})
        self.assertEqual(self.gw.request('HEAD', '/', HTML)[0], 503)   # gate still up: stay
        self.gw.maintenance(False)
        self.assertEqual(self.gw.request('HEAD', '/', HTML)[0], 200)   # gate off: redirect


class LocalGatewayTests(GatewayTests):
    SOURCE = CADDYFILE_LOCAL


def serve(port):
    """Short-lived harness for a manual browser check; Ctrl-C stops and cleans up."""
    app = FakeApp()
    gw = Gateway(CADDYFILE, app.port, port)
    control_port = free_port()

    class Control(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            parts = self.path.strip('/').split('/')
            if parts[:2] == ['__harness', 'mode'] and parts[2:] in (['ok'], ['unavailable']):
                app.mode = parts[2]
            elif parts == ['__harness', 'down']:
                app.stop()
                app.stop = lambda: None
            elif parts[:2] == ['__harness', 'maintenance'] and parts[2:] in (['on'], ['off']):
                gw.maintenance(parts[2] == 'on')
            elif parts[:2] == ['__harness', 'status'] and len(parts) == 3:
                gw.set_status(parts[2])
                app.ready_operation = OP if parts[2] == 'complete' else None
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(204)
            self.end_headers()

    control = ThreadingHTTPServer(('127.0.0.1', control_port), Control)
    print('gateway http://127.0.0.1:%d control http://127.0.0.1:%d' % (gw.port, control_port),
          flush=True)
    try:
        control.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        control.server_close()
        gw.stop()
        app.stop()


if __name__ == '__main__':
    if sys.argv[1:2] == ['serve']:
        signal.signal(signal.SIGTERM, lambda *a: (_ for _ in ()).throw(KeyboardInterrupt))
        serve(int(sys.argv[2]))
    else:
        unittest.main()
