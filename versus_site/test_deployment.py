"""
Behaviour behind the Caddy gateway and static deployment invariants.

The proxy tests reproduce what Caddy sends (Host, X-Forwarded-Proto and a
single X-Forwarded-For) against the production HTTPS + trusted-proxy settings.
No real proxy or container runs here.
"""

import re
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import Client, SimpleTestCase, TestCase, override_settings

try:
    import yaml
except ImportError:  # PyYAML is a test-only convenience, not a dependency.
    yaml = None

BASE_DIR = Path(__file__).resolve().parent.parent
HOST = 'music.example.com'
ORIGIN = f'https://{HOST}'
LOGIN_URL = '/accounts/login/'
LOGOUT_URL = '/accounts/logout/'

PRODUCTION = dict(
    DEBUG=False,
    ALLOWED_HOSTS=[HOST],
    CSRF_TRUSTED_ORIGINS=[ORIGIN],
    SECURE_SSL_REDIRECT=True,
    SESSION_COOKIE_SECURE=True,
    CSRF_COOKIE_SECURE=True,
    SECURE_HSTS_SECONDS=0,
    SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO', 'https'),
    VERSUS_TRUST_PROXY=True,
    USE_X_FORWARDED_HOST=False,
    USE_X_FORWARDED_PORT=False,
)


@override_settings(**PRODUCTION)
class ProxiedHttpsTests(TestCase):
    password = 'proxy-test-password-1'

    def setUp(self):
        self.user = get_user_model().objects.create_user('alice', password=self.password)
        self.client = self.proxied_client()

    def proxied_client(self, proto='https', xff='203.0.113.10', **extra):
        headers = {'HTTP_HOST': HOST, 'REMOTE_ADDR': '172.18.0.3'}
        if proto is not None:
            headers['HTTP_X_FORWARDED_PROTO'] = proto
        if xff is not None:
            headers['HTTP_X_FORWARDED_FOR'] = xff
        headers.update(extra)
        return Client(enforce_csrf_checks=True, **headers)

    def csrf_token(self, client):
        response = client.get(LOGIN_URL)
        self.assertEqual(response.status_code, 200)
        cookie = response.cookies['csrftoken']
        self.assertTrue(cookie['secure'])
        self.assertEqual(cookie['samesite'], 'Lax')
        return cookie.value

    def login(self, client, **headers):
        token = self.csrf_token(client)
        return client.post(
            LOGIN_URL,
            {'username': 'alice', 'password': self.password, 'csrfmiddlewaretoken': token},
            headers={'Origin': ORIGIN, **headers},
        )

    def test_plain_http_from_proxy_redirects_to_https(self):
        for proto in ('http', None, 'HTTPS ', '', 'ftp'):
            client = self.proxied_client(proto=proto)
            response = client.get('/some/page/?x=1')
            self.assertEqual(response.status_code, 301, proto)
            self.assertEqual(response['Location'], f'https://{HOST}/some/page/?x=1')

    def test_redirect_ignores_forwarded_host(self):
        client = self.proxied_client(proto='http', HTTP_X_FORWARDED_HOST='evil.example')
        self.assertEqual(client.get('/')['Location'], f'https://{HOST}/')

    def test_unknown_host_is_rejected(self):
        client = Client(HTTP_HOST='evil.example', HTTP_X_FORWARDED_PROTO='https',
                        HTTP_X_FORWARDED_FOR='203.0.113.10')
        self.assertEqual(client.get(LOGIN_URL).status_code, 400)

    def test_missing_forwarded_for_is_rejected_before_anything_else(self):
        self.assertEqual(self.proxied_client(xff=None).get(LOGIN_URL).status_code, 400)

    def test_hsts_not_sent_by_default(self):
        self.assertFalse(self.client.get(LOGIN_URL).has_header('Strict-Transport-Security'))

    @override_settings(SECURE_HSTS_SECONDS=3600)
    def test_hsts_when_configured_has_no_subdomains_or_preload(self):
        self.assertEqual(self.client.get(LOGIN_URL)['Strict-Transport-Security'], 'max-age=3600')

    def test_login_sets_secure_httponly_session_cookie(self):
        response = self.login(self.client)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], '/')
        session = response.cookies['sessionid']
        self.assertTrue(session['secure'])
        self.assertTrue(session['httponly'])
        self.assertEqual(session['samesite'], 'Lax')
        self.assertTrue(response.cookies['csrftoken']['secure'])
        self.assertEqual(self.client.get('/').status_code, 200)

    def test_login_redirect_rejects_offsite_next(self):
        token = self.csrf_token(self.client)
        response = self.client.post(
            LOGIN_URL + '?next=https://evil.example/',
            {'username': 'alice', 'password': self.password, 'csrfmiddlewaretoken': token},
            headers={'Origin': ORIGIN},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], '/')

    def test_login_post_without_csrf_token_is_forbidden(self):
        self.csrf_token(self.client)
        response = self.client.post(
            LOGIN_URL, {'username': 'alice', 'password': self.password}, headers={'Origin': ORIGIN}
        )
        self.assertEqual(response.status_code, 403)
        self.assertNotIn('sessionid', response.cookies)

    def test_login_post_from_untrusted_origin_is_forbidden(self):
        for origin in ('https://evil.example', f'http://{HOST}', 'null'):
            response = self.login(self.proxied_client(), Origin=origin)
            self.assertEqual(response.status_code, 403, origin)
            self.assertNotIn('sessionid', response.cookies)

    def test_logout_requires_post_with_csrf_and_clears_session(self):
        self.assertEqual(self.login(self.client).status_code, 302)
        self.assertEqual(self.client.get(LOGOUT_URL).status_code, 405)
        self.assertEqual(self.client.post(LOGOUT_URL, headers={'Origin': ORIGIN}).status_code, 403)
        self.assertEqual(self.client.get('/').status_code, 200)

        token = self.client.cookies['csrftoken'].value
        response = self.client.post(
            LOGOUT_URL, {'csrfmiddlewaretoken': token}, headers={'Origin': ORIGIN}
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], LOGIN_URL)
        self.assertEqual(self.client.cookies['sessionid'].value, '')
        after = self.client.get('/')
        self.assertEqual(after.status_code, 302)
        self.assertTrue(after['Location'].startswith(LOGIN_URL))

    def test_streaming_requires_login_behind_proxy(self):
        response = self.client.get('/tracks/1/audio/')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response['Location'].startswith(LOGIN_URL))


def read(name):
    return (BASE_DIR / name).read_text(encoding='utf-8')


def caddy_site_block(text):
    """The body of the single https:// site block (crude but enough for these files)."""
    match = re.search(r'^https://\{\$MUSIC_HOST\} \{\n(.*)^\}', text, re.M | re.S)
    assert match, 'site block not found'
    return match.group(1)


class CaddyfileInvariantTests(SimpleTestCase):
    def check(self, name):
        text = read(name)
        self.assertRegex(text, r'^\{\s*admin off\s*\}', name)
        site = caddy_site_block(text)
        self.assertIn('reverse_proxy app:8000 {', site)
        self.assertIn('header_up X-Forwarded-For {http.request.remote.host}', site)
        self.assertIn('header_up X-Forwarded-Proto {http.request.scheme}', site)
        self.assertIn('header_up -X-Real-IP', site)
        self.assertIn('header_up -Forwarded', site)
        self.assertNotIn('X-Forwarded-Host', site)
        self.assertNotIn('trusted_proxies', text)
        self.assertRegex(site, r'request_body \{\s*max_size 1MB\s*\}')
        self.assertIn('header -Server', site)
        # Only one site, served over HTTPS (Caddy redirects :80 automatically).
        top_level = [line for line in text.splitlines() if line[:1].strip() and line.endswith('{')]
        self.assertEqual(top_level, ['{', 'https://{$MUSIC_HOST} {'], name)
        self.assertNotRegex(text, r'^http://', name)
        return site

    def test_production_caddyfile(self):
        self.assertNotIn('tls internal', self.check('Caddyfile'))

    def test_local_caddyfile_uses_private_ca(self):
        self.assertIn('tls internal', self.check('Caddyfile.local'))

    def test_local_and_production_differ_only_in_tls(self):
        def strip(text):
            return [
                line for line in text.splitlines()
                if line.strip() != 'tls internal' and not line.startswith('# Private testing only.')
            ]

        self.assertEqual(strip(read('Caddyfile')), strip(read('Caddyfile.local')))

    def test_update_status_and_maintenance_gate(self):
        for name in ('Caddyfile', 'Caddyfile.local'):
            with self.subTest(name=name):
                self.check_update_gate(name)

    def check_update_gate(self, name):
        site = re.sub(r'^\s*#.*$', '', caddy_site_block(read(name)), flags=re.M)
        flat = re.sub(r'\s+', ' ', site)
        # One proxy only: the readiness probe shares the main header_up rules.
        self.assertEqual(site.count('reverse_proxy '), 1)
        self.assertEqual(site.count('header_up X-Forwarded-For'), 1)
        # Only the two read-only mounts are served from disk, never browsed.
        roots = set(re.findall(r'\broot (?:\* )?(\S+)', site))
        self.assertEqual(roots, {'/srv/versus-update/state', '/srv/versus-update/assets'})
        self.assertNotIn('browse', site)
        self.assertNotIn('try_files {path}', site)
        # The state root only ever exposes status.json and the maintenance flag check.
        self.assertNotRegex(site, r'target\.json|admission\.lock')
        self.assertEqual(set(re.findall(r'try_files (\S+)', site)), {'/status.json', '/maintenance'})
        self.assertEqual(
            set(re.findall(r'rewrite \* (\S+)', site)),
            {'/maintenance.html', '/maintenance.css', '/maintenance.js', '/status.json'},
        )
        self.assertIn(
            'handle @update_status_file { root * /srv/versus-update/state rewrite * /status.json '
            'header Content-Type application/json file_server }',
            flat,
        )
        self.assertIn('@update_status_file { path /_update/status.json file {', flat)
        self.assertIn('respond `{"error":"status_unavailable"}` 404', site)
        # Exact public paths; /_update/ready GET/HEAD bypasses the area and the gate.
        for matcher in (
            '@update_page path /_update /_update/',
            '@update_css path /_update/maintenance.css',
            '@update_js path /_update/maintenance.js',
        ):
            self.assertIn(matcher, flat)
        bypass = 'not { path /_update/ready method GET HEAD }'
        self.assertIn('@update_area { path /_update /_update/* ' + bypass + ' }', flat)
        self.assertIn('@maintenance { file { root /srv/versus-update/state try_files /maintenance } ' + bypass + ' }', flat)
        self.assertIn('@update_write not method GET HEAD', flat)
        self.assertIn('respond `{"error":"method_not_allowed"}` 405', site)
        # Explicit order: status area, then the gate, then the app.
        area = flat.index('handle @update_area {')
        gate = flat.index('handle @maintenance {')
        proxy = flat.index('reverse_proxy app:8000 {')
        self.assertLess(flat.index('route {'), area)
        self.assertLess(area, gate)
        self.assertLess(gate, proxy)
        # Status responses are never cached or sniffed.
        area_block = flat[area:gate]
        self.assertIn('Cache-Control no-store', area_block)
        self.assertIn('X-Content-Type-Options nosniff', area_block)
        self.assertIn("default-src 'none'; script-src 'self'", area_block)
        # Gate: HTML 503 for reads, JSON 503 for writes, both no-store with Retry-After.
        gate_block = flat[gate:proxy]
        self.assertIn('Retry-After 30', gate_block)
        self.assertIn('Cache-Control no-store', gate_block)
        self.assertIn('handle @maintenance_read {', gate_block)
        self.assertIn('file_server { status 503 }', gate_block)
        self.assertIn('respond `{"error":"maintenance","status_url":"/_update/"}` 503', gate_block)
        # Upstream 502/503/504: maintenance page for navigations only.
        self.assertIn('@upstream_unavailable status 502 503 504', flat)
        self.assertIn(
            '@upstream_navigation { method GET HEAD header Accept *text/html* not path /_update/* }', flat
        )
        self.assertIn('handle { copy_response_headers copy_response }', flat)
        self.assertEqual(flat.count('file_server { status 503 }'), 3)
        errors = flat[flat.index('handle_errors 502 503 504 {'):]
        self.assertIn('@error_update path /_update/*', errors)
        self.assertIn('respond `{"ready":false}` 503', errors)
        self.assertIn('@error_navigation { method GET HEAD header Accept *text/html* }', errors)
        self.assertIn('Cache-Control no-store', errors)


class ComposeInvariantTests(SimpleTestCase):
    def setUp(self):
        if yaml is None:
            self.skipTest('PyYAML not installed; compose.yaml structure not parsed')
        self.compose = yaml.safe_load(read('compose.yaml'))
        self.app = self.compose['services']['app']
        self.gateway = self.compose['services']['gateway']

    def test_only_expected_services(self):
        self.assertEqual(set(self.compose['services']), {'app', 'gateway'})

    def test_app_is_not_published(self):
        self.assertNotIn('ports', self.app)
        self.assertNotIn('network_mode', self.app)
        self.assertEqual(self.app['networks'], ['backend'])

    def test_app_production_environment(self):
        env = self.app['environment']
        self.assertEqual(env['DJANGO_DEBUG'], 'false')
        self.assertEqual(env['DJANGO_HTTPS'], 'true')
        self.assertEqual(env['DJANGO_TRUST_PROXY'], 'true')
        self.assertEqual(env['DJANGO_SECRET_KEY'], '${DJANGO_SECRET_KEY:?Set a generated secret in .env}')
        self.assertTrue(env['DJANGO_CSRF_TRUSTED_ORIGINS'].startswith('${MUSIC_ORIGIN:-https://'))
        self.assertEqual(env['DJANGO_HSTS_SECONDS'], '${DJANGO_HSTS_SECONDS:-0}')
        self.assertEqual(env['DJANGO_DB_PATH'], '/app/db/db.sqlite3')

    def test_app_hardening_and_read_only_mounts(self):
        self.assertEqual(self.app['cap_drop'], ['ALL'])
        self.assertIn('no-new-privileges:true', self.app['security_opt'])
        binds = {v['target']: v for v in self.app['volumes'] if isinstance(v, dict)}
        for target in ('/music', '/app/config.json'):
            self.assertTrue(binds[target]['read_only'], target)
            self.assertFalse(binds[target]['bind']['create_host_path'], target)
        self.assertTrue(binds['/music']['source'].startswith('${MUSIC_PATH:?'))
        self.assertIn('app_data:/app/db', self.app['volumes'])

    def test_gateway_binds_loopback_by_default(self):
        self.assertEqual(self.gateway['networks'], ['backend'])
        self.assertIn('no-new-privileges:true', self.gateway['security_opt'])
        self.assertEqual(len(self.gateway['ports']), 2)
        for port in self.gateway['ports']:
            self.assertTrue(port.startswith('${GATEWAY_BIND_IP:-127.0.0.1}:'), port)
        self.assertTrue(self.gateway['ports'][0].endswith(':80'))
        self.assertTrue(self.gateway['ports'][1].endswith(':443'))
        caddyfile = next(v for v in self.gateway['volumes'] if isinstance(v, dict))
        self.assertEqual(caddyfile['source'], '${CADDY_CONFIG:-./Caddyfile.local}')
        self.assertEqual(caddyfile['target'], '/etc/caddy/Caddyfile')
        self.assertTrue(caddyfile['read_only'])

    def binds(self, service):
        return {v['target']: v for v in service['volumes'] if isinstance(v, dict)}

    def test_update_mounts_are_read_only_binds_with_safe_defaults(self):
        expected = {
            'app': {
                '/run/versus-update': '${VERSUS_UPDATE_HOST_STATE_DIR:-./deployment/state}',
                '/run/versus-update-ssh': '${VERSUS_UPDATE_SECRETS_DIR:-./deployment/credentials}',
            },
            'gateway': {
                '/srv/versus-update/assets': '${VERSUS_UPDATE_ASSETS_DIR:-./deployment/public}',
                '/srv/versus-update/state': '${VERSUS_UPDATE_HOST_STATE_DIR:-./deployment/state}',
            },
        }
        for name, mounts in expected.items():
            binds = self.binds(self.compose['services'][name])
            for target, source in mounts.items():
                with self.subTest(service=name, target=target):
                    bind = binds[target]
                    self.assertEqual(bind['type'], 'bind')
                    self.assertEqual(bind['source'], source)
                    self.assertTrue(bind['read_only'])
                    self.assertFalse(bind['bind']['create_host_path'])
        # Default sources are tracked, empty placeholders (fresh checkout runs).
        for path in ('deployment/state', 'deployment/credentials', 'deployment/public'):
            self.assertTrue((BASE_DIR / path).is_dir(), path)
        # The gateway never sees credentials; the app never gets the assets.
        self.assertNotIn('/run/versus-update-ssh', self.binds(self.gateway))
        for service in (self.app, self.gateway):
            for volume in service['volumes']:
                source = volume['source'] if isinstance(volume, dict) else volume
                self.assertNotIn('docker.sock', source)
                self.assertNotIn('private', source)

    def test_exact_mount_sets(self):
        self.assertEqual(
            [v if isinstance(v, str) else v['target'] for v in self.app['volumes']],
            ['app_data:/app/db', '/music', '/app/config.json',
             '/run/versus-update', '/run/versus-update-ssh'],
        )
        self.assertEqual(
            [v if isinstance(v, str) else v['target'] for v in self.gateway['volumes']],
            ['/etc/caddy/Caddyfile', '/srv/versus-update/assets',
             '/srv/versus-update/state', 'caddy_data:/data', 'caddy_config:/config'],
        )

    def test_update_feature_disabled_by_default(self):
        env = self.app['environment']
        self.assertEqual(env['VERSUS_UPDATE_ENABLED'], '${VERSUS_UPDATE_ENABLED:-false}')
        # An empty state dir keeps the write gate off until the host initialises it.
        self.assertEqual(env['VERSUS_UPDATE_STATE_DIR'], '${VERSUS_UPDATE_STATE_DIR:-}')
        self.assertEqual(env['VERSUS_UPDATE_SSH_KEY_FILE'], '/run/versus-update-ssh/id_ed25519')
        self.assertEqual(env['VERSUS_UPDATE_KNOWN_HOSTS_FILE'], '/run/versus-update-ssh/known_hosts')
        self.assertEqual(env['VERSUS_UPDATE_GITHUB_TOKEN_FILE'], '${VERSUS_UPDATE_GITHUB_TOKEN_FILE:-}')
        # The image's APP_COMMIT must not be overridden at runtime.
        self.assertNotIn('APP_COMMIT', env)
        self.assertEqual(self.app['build'], {'context': '.', 'args': {'APP_COMMIT': '${APP_COMMIT:-}'}})

    def test_app_image_is_pinned_by_the_update_helper(self):
        # The host helper writes VERSUS_APP_IMAGE=versus-update:<commit>-<op> into .env after a
        # healthy update so a plain `compose up --no-build` keeps that image.
        self.assertEqual(self.app['image'], '${VERSUS_APP_IMAGE:-versus-app}')
        self.assertNotIn('VERSUS_APP_IMAGE', self.app['environment'])
        self.assertEqual(self.app['restart'], 'unless-stopped')

    def test_placeholders_are_empty_and_ignored(self):
        for path in ('deployment/state', 'deployment/credentials'):
            tracked = sorted(p.name for p in (BASE_DIR / path).iterdir() if p.name != '.DS_Store')
            self.assertEqual(tracked, ['.gitkeep'], path)
        lines = read('.gitignore').splitlines()
        for line in ('deployment/state/*', '!deployment/state/.gitkeep',
                     'deployment/credentials/*', '!deployment/credentials/.gitkeep'):
            self.assertIn(line, lines)

    def test_logs_are_rotated(self):
        for service in (self.app, self.gateway):
            self.assertEqual(service['logging']['driver'], 'json-file')
            self.assertIn('max-size', service['logging']['options'])


class ImageInvariantTests(SimpleTestCase):
    def test_dockerfile_runs_unprivileged_single_worker(self):
        text = read('Dockerfile')
        self.assertIn('\nUSER versus\n', text)
        self.assertLess(text.index('USER versus'), text.index('ENTRYPOINT'))
        self.assertIn('"--workers", "1"', text)
        self.assertIn('"--bind", "0.0.0.0:8000"', text)
        self.assertIn('COPY config.docker.json ./config.json', text)
        self.assertNotRegex(text, r'COPY \. ')

    def test_sources_are_readable_before_switching_to_runtime_user(self):
        text = read('Dockerfile')
        permissions = 'RUN chmod -R a+rX /app /usr/local/bin/docker-entrypoint.sh'
        self.assertIn(permissions, text)
        self.assertLess(text.rindex('\nCOPY '), text.index(permissions))
        self.assertLess(text.index(permissions), text.index('\nUSER versus\n'))

    def test_dockerfile_update_wiring(self):
        text = read('Dockerfile')
        self.assertIn("ARG APP_COMMIT=''", text)
        self.assertIn('APP_COMMIT=${APP_COMMIT}', text)
        self.assertIn('org.opencontainers.image.revision="${APP_COMMIT}"', text)
        self.assertLess(text.index('ARG APP_COMMIT'), text.index('ENV '))
        # SSH client only, no recommends, no apt cache, installed before USER.
        self.assertIn('apt-get install --no-install-recommends -y openssh-client', text)
        self.assertIn('rm -rf /var/lib/apt/lists/*', text)
        self.assertNotRegex(text, r'openssh-server|\bsudo\b|docker\.io|docker-ce|docker\.sock')
        self.assertLess(text.index('openssh-client'), text.index('USER versus'))
        # Only the shared protocol enters the image, never the host helper.
        self.assertIn('COPY deployment/__init__.py deployment/protocol.py ./deployment/', text)
        self.assertNotRegex(text, r'COPY deployment/(?!__init__\.py deployment/protocol\.py)')

    def test_dockerignore_admits_only_the_protocol(self):
        lines = read('.dockerignore').splitlines()
        admitted = [line for line in lines if line.startswith('!deployment')]
        self.assertEqual(admitted, ['!deployment/__init__.py', '!deployment/protocol.py'])

    def test_dockerignore_excludes_secrets_and_data(self):
        lines = read('.dockerignore').splitlines()
        self.assertEqual(lines[1], '**')
        for pattern in ('**/.env*', '**/*.sqlite3*', '**/*.pem', '**/*.key'):
            self.assertIn(pattern, lines)
        self.assertNotIn('!config.json', lines)
        self.assertNotIn('!db/', lines)

    def test_entrypoint_requires_secret(self):
        text = read('docker-entrypoint.sh')
        self.assertIn('set -eu', text)
        self.assertLess(text.index('DJANGO_SECRET_KEY'), text.index('migrate'))

    def test_env_example_has_no_values_for_secrets(self):
        values = dict(
            line.split('=', 1) for line in read('.env.example').splitlines()
            if line and not line.startswith('#')
        )
        for name in ('DJANGO_SECRET_KEY', 'DISCOGS_TOKEN', 'GEMINI_API_KEY'):
            self.assertEqual(values[name], '', name)
        self.assertEqual(values['GATEWAY_BIND_IP'], '127.0.0.1')
        self.assertEqual(values['DJANGO_HSTS_SECONDS'], '0')
        self.assertEqual(values['VERSUS_UPDATE_ENABLED'], 'false')
        for name in ('VERSUS_UPDATE_STATE_DIR', 'VERSUS_UPDATE_SSH_HOST',
                     'VERSUS_UPDATE_SSH_USER', 'VERSUS_UPDATE_GITHUB_TOKEN_FILE', 'VERSUS_APP_IMAGE'):
            self.assertEqual(values[name], '', name)
