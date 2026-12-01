import json
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from axes.models import AccessAttempt
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from versus_site import security

BASE_DIR = Path(__file__).resolve().parent.parent
STRONG_SECRET = 'k9Vt2pQx7Lm4Rz8Wn3Yb6Hc1Jd5Fg0Sa-Ue_Io9Pk2Xl7Mq4Nr8Tv3Bw6Zy1Ce5'
LOGIN_URL = '/accounts/login/'
ADMIN_LOGIN_URL = '/admin/login/'


def load_settings(env):
    """Import settings in a fresh interpreter with only the given DJANGO_* env."""
    child_env = {k: v for k, v in os.environ.items() if not k.startswith('DJANGO_')}
    child_env.update(env)
    child_env['DJANGO_SETTINGS_MODULE'] = 'versus_site.settings'
    code = (
        'import json\n'
        'from django.conf import settings\n'
        'names = ["DEBUG", "ALLOWED_HOSTS", "CSRF_TRUSTED_ORIGINS", "SECURE_SSL_REDIRECT",'
        ' "SESSION_COOKIE_SECURE", "CSRF_COOKIE_SECURE", "SECURE_HSTS_SECONDS",'
        ' "SECURE_HSTS_INCLUDE_SUBDOMAINS", "SECURE_HSTS_PRELOAD", "SECURE_PROXY_SSL_HEADER",'
        ' "VERSUS_TRUST_PROXY", "USE_X_FORWARDED_HOST", "MAILERS", "SILENCED_SYSTEM_CHECKS"]\n'
        'print(json.dumps({n: getattr(settings, n) for n in names}))\n'
    )
    result = subprocess.run(
        [sys.executable, '-c', code], cwd=BASE_DIR, env=child_env,
        capture_output=True, text=True, timeout=60,
    )
    return result


class SettingsContractTests(TestCase):
    https_env = {
        'DJANGO_DEBUG': 'false',
        'DJANGO_HTTPS': 'true',
        'DJANGO_SECRET_KEY': STRONG_SECRET,
        'DJANGO_ALLOWED_HOSTS': 'music.example.com',
        'DJANGO_CSRF_TRUSTED_ORIGINS': 'https://music.example.com',
    }

    def assertRejected(self, env, fragment):
        result = load_settings(env)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('ImproperlyConfigured', result.stderr)
        self.assertIn(fragment, result.stderr)

    def loaded(self, env):
        result = load_settings(env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_local_development_defaults_are_preserved(self):
        values = self.loaded({})
        self.assertTrue(values['DEBUG'])
        self.assertEqual(values['ALLOWED_HOSTS'], ['localhost', '127.0.0.1', '[::1]'])
        self.assertFalse(values['SECURE_SSL_REDIRECT'])
        self.assertFalse(values['SESSION_COOKIE_SECURE'])
        self.assertIsNone(values['SECURE_PROXY_SSL_HEADER'])
        self.assertFalse(values['VERSUS_TRUST_PROXY'])

    def test_debug_false_rejects_missing_default_or_weak_secret(self):
        self.assertRejected({'DJANGO_DEBUG': 'false'}, 'DJANGO_SECRET_KEY')
        self.assertRejected({'DJANGO_DEBUG': 'false', 'DJANGO_SECRET_KEY': ''}, 'DJANGO_SECRET_KEY')
        self.assertRejected({'DJANGO_DEBUG': 'false', 'DJANGO_SECRET_KEY': 'short'}, 'DJANGO_SECRET_KEY')
        self.assertRejected({'DJANGO_DEBUG': 'false', 'DJANGO_SECRET_KEY': 'a' * 60}, 'DJANGO_SECRET_KEY')

    def test_debug_false_without_https_keeps_plain_http(self):
        values = self.loaded({'DJANGO_DEBUG': 'false', 'DJANGO_SECRET_KEY': STRONG_SECRET})
        self.assertFalse(values['DEBUG'])
        self.assertFalse(values['SECURE_SSL_REDIRECT'])

    def test_invalid_boolean_is_rejected(self):
        self.assertRejected({'DJANGO_HTTPS': 'maybe'}, 'DJANGO_HTTPS')

    def test_https_mode_enables_secure_settings_with_hsts_off_by_default(self):
        values = self.loaded(self.https_env)
        self.assertTrue(values['SECURE_SSL_REDIRECT'])
        self.assertTrue(values['SESSION_COOKIE_SECURE'])
        self.assertTrue(values['CSRF_COOKIE_SECURE'])
        self.assertEqual(values['SECURE_HSTS_SECONDS'], 0)
        self.assertFalse(values['SECURE_HSTS_INCLUDE_SUBDOMAINS'])
        self.assertFalse(values['SECURE_HSTS_PRELOAD'])
        self.assertIsNone(values['SECURE_PROXY_SSL_HEADER'])

    def test_https_hsts_is_configurable_but_never_subdomains_or_preload(self):
        values = self.loaded({**self.https_env, 'DJANGO_HSTS_SECONDS': '3600'})
        self.assertEqual(values['SECURE_HSTS_SECONDS'], 3600)
        self.assertFalse(values['SECURE_HSTS_INCLUDE_SUBDOMAINS'])
        self.assertFalse(values['SECURE_HSTS_PRELOAD'])
        self.assertRejected({**self.https_env, 'DJANGO_HSTS_SECONDS': '-1'}, 'DJANGO_HSTS_SECONDS')

    def test_https_rejects_debug_and_weak_secret(self):
        self.assertRejected({**self.https_env, 'DJANGO_DEBUG': 'true'}, 'DJANGO_DEBUG')
        self.assertRejected({**self.https_env, 'DJANGO_SECRET_KEY': 'weak'}, 'DJANGO_SECRET_KEY')

    def test_https_requires_explicit_exact_hosts(self):
        env = dict(self.https_env)
        del env['DJANGO_ALLOWED_HOSTS']
        self.assertRejected(env, 'DJANGO_ALLOWED_HOSTS')
        for host in ('*', '.example.com', '*.example.com', 'music.example.com:443'):
            self.assertRejected({**self.https_env, 'DJANGO_ALLOWED_HOSTS': host}, 'DJANGO_ALLOWED_HOSTS')

    def test_https_requires_exact_https_csrf_origins(self):
        env = dict(self.https_env)
        del env['DJANGO_CSRF_TRUSTED_ORIGINS']
        self.assertRejected(env, 'DJANGO_CSRF_TRUSTED_ORIGINS')
        for origin in ('http://music.example.com', 'https://*.example.com', 'https://music.example.com/x', 'music.example.com'):
            self.assertRejected({**self.https_env, 'DJANGO_CSRF_TRUSTED_ORIGINS': origin}, 'DJANGO_CSRF_TRUSTED_ORIGINS')

    def test_trust_proxy_uses_forwarded_proto_only_when_opted_in(self):
        values = self.loaded({**self.https_env, 'DJANGO_TRUST_PROXY': 'true'})
        self.assertEqual(values['SECURE_PROXY_SSL_HEADER'], ['HTTP_X_FORWARDED_PROTO', 'https'])
        self.assertTrue(values['VERSUS_TRUST_PROXY'])
        self.assertFalse(values['USE_X_FORWARDED_HOST'])


class LoginThrottleTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('alice', password='correct-horse-1')
        self.admin = get_user_model().objects.create_superuser('root', password='correct-horse-2')

    def post(self, url, username, password, ip='10.0.0.1', **headers):
        return Client(REMOTE_ADDR=ip).post(
            url, {'username': username, 'password': password}, headers=headers
        )

    def fail(self, url, username, times, ip='10.0.0.1', **headers):
        for _ in range(times):
            response = self.post(url, username, 'wrong', ip=ip, **headers)
            self.assertNotEqual(response.status_code, 429)

    def assertLockedOut(self, response):
        self.assertEqual(response.status_code, 429)
        self.assertTrue(response['Content-Type'].startswith('text/plain'))
        self.assertEqual(response['Retry-After'], '900')
        body = response.content.decode()
        self.assertIn('Too many failed login attempts', body)
        self.assertNotIn('alice', body)
        self.assertNotIn('root', body)

    def test_policy_settings(self):
        self.assertEqual(settings.AXES_FAILURE_LIMIT, 5)
        self.assertEqual(settings.AXES_COOLOFF_TIME, timedelta(minutes=15))
        self.assertEqual(settings.AXES_LOCKOUT_PARAMETERS, ['ip_address', 'username'])
        self.assertEqual(settings.AUTHENTICATION_BACKENDS[0], 'axes.backends.AxesStandaloneBackend')

    def test_failures_are_stored_in_database(self):
        self.fail(LOGIN_URL, 'alice', 2)
        self.assertEqual(AccessAttempt.objects.get(username='alice').failures_since_start, 2)

    def test_normal_login_locks_out_with_generic_429_even_for_correct_password(self):
        self.fail(LOGIN_URL, 'alice', 4)
        self.assertLockedOut(self.post(LOGIN_URL, 'alice', 'wrong'))
        self.assertLockedOut(self.post(LOGIN_URL, 'alice', 'correct-horse-1'))

    def test_admin_login_is_throttled(self):
        self.fail(ADMIN_LOGIN_URL, 'root', 4)
        self.assertLockedOut(self.post(ADMIN_LOGIN_URL, 'root', 'wrong'))
        self.assertLockedOut(self.post(ADMIN_LOGIN_URL, 'root', 'correct-horse-2'))

    def test_ip_limit_across_usernames(self):
        for name in ('u1', 'u2', 'u3', 'u4'):
            self.fail(LOGIN_URL, name, 1, ip='10.0.0.9')
        self.assertLockedOut(self.post(LOGIN_URL, 'u5', 'wrong', ip='10.0.0.9'))
        # Locked IP cannot log in as a different, valid user either.
        self.assertLockedOut(self.post(LOGIN_URL, 'alice', 'correct-horse-1', ip='10.0.0.9'))

    def test_username_limit_across_ips(self):
        for i in range(4):
            self.fail(LOGIN_URL, 'alice', 1, ip=f'10.0.1.{i}')
        self.assertLockedOut(self.post(LOGIN_URL, 'alice', 'wrong', ip='10.0.1.200'))

    def test_spoofed_forwarded_headers_do_not_bypass_ip_limit(self):
        for i in range(4):
            self.fail(LOGIN_URL, f'x{i}', 1, ip='10.0.0.7', X_FORWARDED_FOR=f'203.0.113.{i}', X_REAL_IP=f'198.51.100.{i}')
        response = self.post(LOGIN_URL, 'x9', 'wrong', ip='10.0.0.7', X_FORWARDED_FOR='203.0.113.99')
        self.assertLockedOut(response)
        self.assertEqual(set(AccessAttempt.objects.values_list('ip_address', flat=True)), {'10.0.0.7'})

    def test_success_resets_counters(self):
        self.fail(LOGIN_URL, 'alice', 4)
        self.assertEqual(self.post(LOGIN_URL, 'alice', 'correct-horse-1').status_code, 302)
        self.assertFalse(AccessAttempt.objects.filter(username='alice').exists())
        self.fail(LOGIN_URL, 'alice', 4)

    def test_lockout_expires_after_fifteen_minutes_and_is_not_extended(self):
        self.fail(LOGIN_URL, 'alice', 4)
        self.assertLockedOut(self.post(LOGIN_URL, 'alice', 'wrong'))
        start = timezone.now()

        def at(delta):
            moment = start + delta
            # Axes stamps each request with axes.handlers.proxy.now().
            return patch('axes.handlers.proxy.now', lambda: moment), patch('django.utils.timezone.now', lambda: moment)

        # Attempts during lockout must not push the expiry further out.
        p1, p2 = at(timedelta(minutes=14))
        with p1, p2:
            self.assertLockedOut(self.post(LOGIN_URL, 'alice', 'wrong'))
            self.assertLockedOut(self.post(LOGIN_URL, 'alice', 'correct-horse-1'))
        p1, p2 = at(timedelta(minutes=15, seconds=5))
        with p1, p2:
            self.assertEqual(self.post(LOGIN_URL, 'alice', 'correct-horse-1').status_code, 302)

    def test_admin_reset_command_clears_lockout(self):
        from django.core.management import call_command

        self.fail(LOGIN_URL, 'alice', 4)
        self.assertLockedOut(self.post(LOGIN_URL, 'alice', 'wrong'))
        self.assertLockedOut(self.post(LOGIN_URL, 'alice', 'correct-horse-1'))
        call_command('axes_reset_username', 'alice', stdout=open(os.devnull, 'w'))
        call_command('axes_reset_ip', '10.0.0.1', stdout=open(os.devnull, 'w'))
        self.assertEqual(self.post(LOGIN_URL, 'alice', 'correct-horse-1').status_code, 302)

    def test_admin_can_view_access_attempts(self):
        self.fail(LOGIN_URL, 'alice', 1, ip='10.0.0.3')
        client = Client()
        client.force_login(self.admin)
        response = client.get(reverse('admin:axes_accessattempt_changelist'))
        self.assertEqual(response.status_code, 200)

    def test_get_login_page_is_never_locked(self):
        self.fail(LOGIN_URL, 'alice', 4)
        self.assertLockedOut(self.post(LOGIN_URL, 'alice', 'wrong'))
        self.assertEqual(Client(REMOTE_ADDR='10.0.0.1').get(LOGIN_URL).status_code, 200)

    def test_test_client_login_requires_request(self):
        from django.http import HttpRequest

        request = HttpRequest()
        request.META['REMOTE_ADDR'] = '127.0.0.1'
        self.assertTrue(Client().login(request=request, username='alice', password='correct-horse-1'))


@override_settings(VERSUS_TRUST_PROXY=True)
class TrustedProxyTests(TestCase):
    def setUp(self):
        get_user_model().objects.create_user('alice', password='correct-horse-1')

    def post(self, xff, socket_ip='172.18.0.2', username='bob'):
        headers = {} if xff is None else {'X_FORWARDED_FOR': xff}
        return Client(REMOTE_ADDR=socket_ip).post(
            LOGIN_URL, {'username': username, 'password': 'wrong'}, headers=headers
        )

    def test_single_forwarded_ip_is_used(self):
        self.assertEqual(self.post('203.0.113.5').status_code, 200)
        self.assertEqual(list(AccessAttempt.objects.values_list('ip_address', flat=True)), ['203.0.113.5'])

    def test_ipv6_is_normalised(self):
        self.post('2001:DB8::0001')
        self.assertEqual(AccessAttempt.objects.get().ip_address, '2001:db8::1')

    def test_missing_or_malformed_forwarded_for_fails_closed(self):
        for value in (None, '', 'not-an-ip', '203.0.113.5, 10.0.0.1', '203.0.113.5:80', '999.1.1.1'):
            response = self.post(value)
            self.assertEqual(response.status_code, 400, value)
        self.assertFalse(AccessAttempt.objects.exists())

    def test_forwarded_ip_limits_per_client(self):
        for i in range(4):
            self.post('203.0.113.5', username=f'bob{i}')
        self.assertEqual(self.post('203.0.113.5', username='bob9').status_code, 429)
        # Same proxy socket address, different real client: not locked.
        self.assertEqual(self.post('203.0.113.6', username='carol').status_code, 200)


class HelperTests(TestCase):
    def test_parse_single_ip(self):
        self.assertEqual(security.parse_single_ip(' 10.0.0.1 '), '10.0.0.1')
        self.assertIsNone(security.parse_single_ip('10.0.0.1,10.0.0.2'))
        self.assertIsNone(security.parse_single_ip(''))
        self.assertIsNone(security.parse_single_ip('localhost'))

    def test_weak_secret_detection(self):
        self.assertTrue(security.is_weak_secret(''))
        self.assertTrue(security.is_weak_secret('django-insecure-' + 'x' * 60))
        self.assertFalse(security.is_weak_secret(STRONG_SECRET))


class NoMailServiceTests(TestCase):
    https_env = SettingsContractTests.https_env

    def test_password_reset_routes_are_not_served(self):
        client = Client()
        for url in (
            '/accounts/password_reset/', '/accounts/password_reset/done/',
            '/accounts/reset/MQ/set-password/', '/accounts/reset/done/',
        ):
            self.assertEqual(client.get(url).status_code, 404, url)
            self.assertEqual(client.post(url, {'email': 'x@example.com'}).status_code, 404, url)

    def test_kept_auth_route_names(self):
        self.assertEqual(reverse('login'), '/accounts/login/')
        self.assertEqual(reverse('logout'), '/accounts/logout/')
        self.assertEqual(reverse('password_change'), '/accounts/password_change/')
        self.assertEqual(reverse('password_change_done'), '/accounts/password_change/done/')

    def test_password_change_renders_for_logged_in_user(self):
        user = get_user_model().objects.create_user('changer', password='not-a-real-password')
        client = Client()
        client.force_login(user)
        self.assertEqual(client.get(reverse('password_change')).status_code, 200)
        self.assertEqual(client.get(reverse('password_change_done')).status_code, 200)

    def test_production_has_no_mailer_and_only_silences_w001(self):
        for env in (self.https_env, {'DJANGO_DEBUG': 'false', 'DJANGO_SECRET_KEY': STRONG_SECRET}):
            result = load_settings(env)
            self.assertEqual(result.returncode, 0, result.stderr)
            values = json.loads(result.stdout)
            self.assertEqual(values['MAILERS'], {})
            self.assertEqual(values['SILENCED_SYSTEM_CHECKS'], ['mail.W001'])

    def test_debug_keeps_console_mailer(self):
        values = json.loads(load_settings({}).stdout)
        self.assertEqual(
            values['MAILERS']['default']['BACKEND'], 'django.core.mail.backends.console.EmailBackend'
        )
        self.assertEqual(values['SILENCED_SYSTEM_CHECKS'], [])
