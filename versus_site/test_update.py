"""
Admin-triggered NAS update: shared protocol, configuration, GitHub lookups,
SSH dispatch and the superuser page. No network, SSH or real secrets are used.
"""

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import signing
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from axes.models import AccessAttempt
from deployment import protocol
from library.testing import make_editor
from versus_site.update import config as update_config
from versus_site.update import dispatch as update_dispatch
from versus_site.update import github
from versus_site.update import views as update_views

BASE_DIR = Path(__file__).resolve().parent.parent
OP = '3f2504e0-4f89-41d3-9a0c-0305e82c3301'
SHA = 'a' * 40
OTHER_SHA = 'b' * 40
URL = '/admin/update/'


class ProtocolTests(SimpleTestCase):
    def test_request_round_trip(self):
        data = protocol.build_request(OP, 7, 'v1.2.3', SHA)
        self.assertEqual(protocol.parse_request(data), {'operation_id': OP, 'release_id': 7, 'tag': 'v1.2.3', 'commit': SHA})

    def test_request_rejects_bad_fields(self):
        good = {'operation_id': OP, 'release_id': 7, 'tag': '1.2.3', 'commit': SHA}
        bad = [
            {**good, 'release_id': True},
            {**good, 'release_id': 0},
            {**good, 'release_id': '7'},
            {**good, 'operation_id': OP.upper()},
            {**good, 'operation_id': '{' + OP + '}'},
            {**good, 'commit': SHA.upper()},
            {**good, 'commit': 'a' * 39},
            {**good, 'repo': 'evil/repo'},
            {k: v for k, v in good.items() if k != 'tag'},
        ]
        bad += [{**good, 'tag': t} for t in ('v1.2', 'v1.2.3-rc1', '01.2.3', 'main', '../v1.2.3', 'v1.2.3;id', '-v1.2.3', 'v1.2.3\n')]
        for obj in bad:
            with self.subTest(obj=obj), self.assertRaises(protocol.ProtocolError):
                protocol.parse_request(json.dumps(obj).encode())

    def test_request_size_and_json_limits(self):
        with self.assertRaises(protocol.ProtocolError):
            protocol.parse_request(b' ' * (protocol.MAX_REQUEST_BYTES + 1))
        for data in (b'[]', b'not json', b'{"a": NaN}', b'\xff'):
            with self.subTest(data=data), self.assertRaises(protocol.ProtocolError):
                protocol.parse_request(data)

    def test_ack(self):
        self.assertEqual(protocol.parse_ack(protocol.build_ack(OP, True), OP), (True, None))
        self.assertEqual(protocol.parse_ack(protocol.build_ack(OP, False, 'busy'), OP), (False, 'busy'))
        for data in (
            protocol.build_ack(OP, True).replace(b'3f25', b'4f25'),
            b'{"operation_id": "%s", "accepted": 1}' % OP.encode(),
            b'{"operation_id": "%s", "accepted": true, "extra": 1}' % OP.encode(),
            b'{"operation_id": "%s", "accepted": false}' % OP.encode(),
        ):
            with self.subTest(data=data), self.assertRaises(protocol.ProtocolError):
                protocol.parse_ack(data, OP)

    def test_status(self):
        start = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        data = protocol.build_status(OP, 'building', start, start + timedelta(minutes=1))
        self.assertEqual(json.loads(data), {'operation_id': OP, 'phase': 'building', 'started_at': '2026-12-01T10:00:00Z', 'updated_at': '2026-12-01T10:01:00Z'})
        self.assertEqual(protocol.parse_status(data)['phase'], 'building')
        failed = protocol.build_status(OP, 'failed', start, start, error_code='build_failed')
        self.assertEqual(protocol.parse_status(failed)['error_code'], 'build_failed')
        with self.assertRaises(protocol.ProtocolError):
            protocol.build_status(OP, 'building', start, start, error_code='x')
        with self.assertRaises(protocol.ProtocolError):
            protocol.build_status(OP, 'paused', start, start)
        with self.assertRaises(protocol.ProtocolError):
            protocol.build_status(OP, 'building', start, start - timedelta(seconds=1))
        with self.assertRaises(protocol.ProtocolError):
            protocol.parse_status(json.dumps({**json.loads(data), 'commit': SHA}))
        with self.assertRaises(protocol.ProtocolError):
            protocol.parse_status(json.dumps({**json.loads(data), 'started_at': '2026-12-01T10:00:00+00:00'}))
        self.assertEqual(set(protocol.PHASES), {'accepted', 'preparing', 'building', 'testing', 'quiescing', 'backing_up', 'replacing', 'starting', 'checking', 'complete', 'failed', 'recovery_required'})

    def test_target(self):
        self.assertEqual(protocol.parse_target(protocol.build_target(OP, SHA)), {'operation_id': OP, 'commit': SHA})
        with self.assertRaises(protocol.ProtocolError):
            protocol.parse_target(json.dumps({'operation_id': OP, 'commit': SHA, 'phase': 'complete'}))

    def test_status_url(self):
        self.assertEqual(protocol.status_url(OP), f'/_update/?operation={OP}')
        with self.assertRaises(protocol.ProtocolError):
            protocol.status_url('../x')

    def test_state_files(self):
        with tempfile.TemporaryDirectory() as state:
            self.assertIsNone(protocol.read_status(state))
            now = datetime.now(timezone.utc)
            Path(state, 'status.json').write_bytes(protocol.build_status(OP, 'complete', now, now))
            self.assertEqual(protocol.read_status(state)['phase'], 'complete')
            Path(state, 'target.json').write_bytes(b'x' * (protocol.MAX_STATE_FILE_BYTES + 1))
            with self.assertRaises(protocol.ProtocolError):
                protocol.read_target(state)
            os.remove(Path(state, 'target.json'))
            os.symlink(Path(state, 'status.json'), Path(state, 'target.json'))
            with self.assertRaises(protocol.ProtocolError):
                protocol.read_target(state)
            with self.assertRaises(protocol.ProtocolError):
                protocol.read_state_file(state, 'admission.lock')

    def test_protocol_is_stdlib_only(self):
        code = (
            'import sys; sys.path.insert(0, sys.argv[1]); import deployment, deployment.protocol; '
            'bad = [m for m in sys.modules if m.split(".")[0] in ("django", "axes", "versus_site", "library")]; '
            'sys.exit(1 if bad else 0)'
        )
        result = subprocess.run([sys.executable, '-I', '-c', code, str(BASE_DIR)], cwd=BASE_DIR, check=False)
        self.assertEqual(result.returncode, 0)


class ConfiguredMixin:
    """Creates a complete, valid configuration in a temporary directory."""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory(prefix='versus-update-')
        self.addCleanup(self.tmp.cleanup)
        root = Path(os.path.realpath(self.tmp.name))
        self.key = root / 'id_ed25519'
        self.key.write_text('not a real key\n')
        self.key.chmod(0o600)
        self.known = root / 'known_hosts'
        self.known.write_text('nas.lan ssh-ed25519 AAAAfake\n')
        self.state = root / 'state'
        self.state.mkdir()
        # The host pre-creates the admission lock; without it the gate fails closed.
        (self.state / protocol.ADMISSION_LOCK_FILE).write_bytes(b'')
        self.settings_override = override_settings(
            VERSUS_UPDATE_ENABLED=True,
            VERSUS_UPDATE_SSH_HOST='nas.lan',
            VERSUS_UPDATE_SSH_PORT=2222,
            VERSUS_UPDATE_SSH_USER='versus-deploy',
            VERSUS_UPDATE_SSH_KEY_FILE=str(self.key),
            VERSUS_UPDATE_KNOWN_HOSTS_FILE=str(self.known),
            VERSUS_UPDATE_GITHUB_TOKEN_FILE='',
            VERSUS_UPDATE_STATE_DIR=str(self.state),
            VERSUS_APP_COMMIT=OTHER_SHA,
        )
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)

    def write_status(self, phase, error_code=None):
        now = datetime.now(timezone.utc)
        (self.state / 'status.json').write_bytes(protocol.build_status(OP, phase, now, now, error_code))


class ConfigTests(ConfiguredMixin, SimpleTestCase):
    def test_complete_configuration_is_ready(self):
        config = update_config.load_config()
        self.assertTrue(config.ready, config.problems)
        self.assertEqual(config.ssh_port, 2222)

    def test_disabled_by_default(self):
        with override_settings(VERSUS_UPDATE_ENABLED=False):
            self.assertFalse(update_config.load_config().ready)
        source = (BASE_DIR / 'versus_site' / 'settings.py').read_text()
        self.assertIn("VERSUS_UPDATE_ENABLED = security.env_bool(os.environ, 'VERSUS_UPDATE_ENABLED')", source)
        self.assertIn("VERSUS_UPDATE_STATE_DIR = os.environ.get('VERSUS_UPDATE_STATE_DIR', '')", source)

    def test_invalid_values_are_reported(self):
        cases = {
            'VERSUS_UPDATE_SSH_HOST': ['', '-oProxyCommand=x', 'nas lan', 'nas;id'],
            'VERSUS_UPDATE_SSH_PORT': [0, 70000, '22'],
            'VERSUS_UPDATE_SSH_USER': ['', 'root -o', 'Admin'],
            'VERSUS_UPDATE_SSH_KEY_FILE': ['', 'relative/key', str(self.key) + ' -oX=y', '/nonexistent/key'],
            'VERSUS_UPDATE_KNOWN_HOSTS_FILE': ['', '/nonexistent/known_hosts'],
            'VERSUS_UPDATE_STATE_DIR': ['', '/nonexistent/state'],
            'VERSUS_UPDATE_GITHUB_TOKEN_FILE': ['/nonexistent/token'],
        }
        for name, values in cases.items():
            for value in values:
                with self.subTest(name=name, value=value), override_settings(**{name: value}):
                    config = update_config.load_config()
                    self.assertFalse(config.ready)
                    self.assertTrue(config.problems)

    def test_group_readable_key_rejected(self):
        self.key.chmod(0o640)
        self.assertFalse(update_config.load_config().ready)

    def test_empty_known_hosts_rejected(self):
        self.known.write_text('')
        self.assertFalse(update_config.load_config().ready)

    def test_token_file(self):
        token = Path(self.tmp.name) / 'token'
        token.write_text('ghp_' + 'A' * 36 + '\n')
        with override_settings(VERSUS_UPDATE_GITHUB_TOKEN_FILE=str(os.path.realpath(token))):
            self.assertEqual(update_config.read_github_token(update_config.load_config()), 'ghp_' + 'A' * 36)
            token.write_text('ghp_x\r\nX-Injected: 1')
            with self.assertRaises(ValueError):
                update_config.read_github_token(update_config.load_config())

    def test_current_commit(self):
        for value, expected in ((SHA, SHA), (SHA.upper(), SHA), ('dev', ''), ('', '')):
            with self.subTest(value=value), override_settings(VERSUS_APP_COMMIT=value):
                self.assertEqual(update_config.current_commit(), expected)


class DispatchTests(ConfiguredMixin, SimpleTestCase):
    def run_with(self, stdout=b'', returncode=0, exc=None):
        calls = []

        def run(args, **kwargs):
            calls.append((args, kwargs))
            if exc:
                raise exc
            return subprocess.CompletedProcess(args, returncode, stdout=stdout)

        result = update_dispatch.dispatch(update_config.load_config(), OP, 7, 'v1.2.3', SHA, run=run)
        return result, calls

    def test_ssh_arguments_are_fixed_and_strict(self):
        result, calls = self.run_with(protocol.build_ack(OP, True))
        self.assertEqual(result.outcome, update_dispatch.ACCEPTED)
        args, kwargs = calls[0]
        self.assertEqual(args[0], 'ssh')
        self.assertEqual(args[-3:], ['--', 'nas.lan', 'versus-update'])
        for option in ('BatchMode=yes', 'StrictHostKeyChecking=yes', 'IdentitiesOnly=yes', 'ClearAllForwardings=yes',
                       'ForwardAgent=no', 'RequestTTY=no', f'UserKnownHostsFile={self.known}', f'IdentityFile={self.key}'):
            self.assertIn(option, args)
        self.assertNotIn('StrictHostKeyChecking=no', args)
        self.assertIs(kwargs['shell'], False)
        self.assertEqual(kwargs['stderr'], subprocess.DEVNULL)
        self.assertLessEqual(kwargs['timeout'], 20)
        self.assertEqual(protocol.parse_request(kwargs['input']), {'operation_id': OP, 'release_id': 7, 'tag': 'v1.2.3', 'commit': SHA})
        self.assertNotIn('SSH_AUTH_SOCK', kwargs['env'])

    def test_outcomes(self):
        cases = [
            (dict(stdout=b'banner\n' + protocol.build_ack(OP, True)), update_dispatch.ACCEPTED),
            (dict(stdout=protocol.build_ack(OP, False, 'busy'), returncode=1), update_dispatch.REJECTED),
            (dict(stdout=protocol.build_ack(OP, True), returncode=255), update_dispatch.UNKNOWN),
            (dict(stdout=b'{"operation_id": "x", "accepted": true}'), update_dispatch.UNKNOWN),
            (dict(stdout=b'', returncode=255), update_dispatch.UNKNOWN),
            (dict(exc=subprocess.TimeoutExpired('ssh', 15)), update_dispatch.UNKNOWN),
            (dict(exc=FileNotFoundError()), update_dispatch.FAILED),
        ]
        for kwargs, outcome in cases:
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self.run_with(**kwargs)[0].outcome, outcome)

    def test_not_configured_never_runs(self):
        with override_settings(VERSUS_UPDATE_ENABLED=False):
            result, calls = self.run_with()
        self.assertEqual(result.outcome, update_dispatch.FAILED)
        self.assertEqual(calls, [])


class FakeResponse(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def release_json(rid, tag, draft=False, prerelease=False):
    return {'id': rid, 'tag_name': tag, 'name': f'Release {tag}', 'draft': draft, 'prerelease': prerelease,
            'published_at': '2026-11-30T12:00:00Z', 'html_url': f'https://github.com/adrgod/Versus_platform/releases/tag/{tag}'}


class GitHubTests(SimpleTestCase):
    def fake_open(self, routes):
        seen = []

        def open_(request, timeout=None):
            seen.append((request, timeout))
            body = routes[request.full_url]
            if isinstance(body, Exception):
                raise body
            return FakeResponse(json.dumps(body).encode())

        return mock.patch.object(github._opener, 'open', side_effect=open_), seen

    def test_lists_only_published_stable_releases(self):
        api = 'https://api.github.com/repos/adrgod/Versus_platform'
        patcher, seen = self.fake_open({f'{api}/releases?per_page=30': [
            release_json(1, 'v1.0.0'), release_json(2, 'v1.1.0', draft=True), release_json(3, 'v1.2.0-rc1'),
            release_json(4, 'v1.2.0', prerelease=True), release_json(5, '2.0.0'), {'id': True, 'tag_name': 'v3.0.0', 'draft': False, 'prerelease': False},
        ]})
        with patcher:
            releases = github.list_releases()
        self.assertEqual([r.tag for r in releases], ['v1.0.0', '2.0.0'])
        request, timeout = seen[0]
        self.assertFalse(request.has_header('Authorization'))
        self.assertLessEqual(timeout, 10)

    def test_resolve_uses_token_and_commit_api(self):
        api = 'https://api.github.com/repos/adrgod/Versus_platform'
        patcher, seen = self.fake_open({f'{api}/releases/5': release_json(5, 'v2.0.0'), f'{api}/commits/v2.0.0': {'sha': SHA}})
        with patcher:
            release, commit = github.resolve_release(5, token='ghp_secret')
        self.assertEqual((release.tag, commit), ('v2.0.0', SHA))
        self.assertEqual(seen[0][0].get_header('Authorization'), 'Bearer ghp_secret')

    def test_resolve_rejects_unstable_or_bad_commit(self):
        api = 'https://api.github.com/repos/adrgod/Versus_platform'
        for routes in (
            {f'{api}/releases/5': release_json(5, 'v2.0.0', prerelease=True)},
            {f'{api}/releases/5': release_json(6, 'v2.0.0')},
            {f'{api}/releases/5': release_json(5, 'v2.0.0'), f'{api}/commits/v2.0.0': {'sha': 'abc'}},
        ):
            patcher, _ = self.fake_open(routes)
            with self.subTest(routes=routes), patcher, self.assertRaises(github.ReleaseSourceError):
                github.resolve_release(5)

    def test_errors_are_generic(self):
        api = 'https://api.github.com/repos/adrgod/Versus_platform'
        for exc in (urllib.error.HTTPError('u', 404, 'nf', {}, None), urllib.error.URLError('dns'), TimeoutError()):
            patcher, _ = self.fake_open({f'{api}/releases?per_page=30': exc})
            with self.subTest(exc=exc), patcher, self.assertRaises(github.ReleaseSourceError) as ctx:
                github.list_releases(token='ghp_secret')
            self.assertNotIn('ghp_secret', ctx.exception.message)

    def test_redirects_are_not_followed(self):
        handler = github._NoRedirect()
        self.assertIsNone(handler.redirect_request(None, None, 302, 'Found', {}, 'https://evil.example/'))


@override_settings(AXES_ENABLED=True)
class UpdateViewTests(ConfiguredMixin, TestCase):
    password = 'correct-horse-9'

    def setUp(self):
        super().setUp()
        User = get_user_model()
        self.admin = User.objects.create_superuser('root', password=self.password)
        self.staff = User.objects.create_user('staff', password=self.password, is_staff=True)
        self.editor = make_editor(User.objects.create_user('editor', password=self.password, is_staff=True))
        self.listener = User.objects.create_user('listener', password=self.password)
        self.inactive = User.objects.create_superuser('ghost', password=self.password)
        self.inactive.is_active = False
        self.inactive.save()
        self.client = Client(REMOTE_ADDR='10.0.0.1')
        self.client.force_login(self.admin)
        self.release = github.Release(id=7, tag='v1.2.3', name='One', published_at='', html_url='')
        self.dispatch = mock.patch.object(update_views.update_dispatch, 'dispatch', return_value=update_dispatch.DispatchResult(update_dispatch.ACCEPTED))
        self.dispatch_mock = self.dispatch.start()
        self.addCleanup(self.dispatch.stop)
        resolver = mock.patch.object(update_views.github, 'resolve_release', return_value=(self.release, SHA))
        self.resolve_mock = resolver.start()
        self.addCleanup(resolver.stop)
        lister = mock.patch.object(update_views.github, 'list_releases', return_value=[self.release])
        self.list_mock = lister.start()
        self.addCleanup(lister.stop)

    def selection(self, user=None, op=OP, commit=SHA):
        return update_views.make_token(user or self.admin, op, self.release, commit)

    def post(self, client=None, password=None, selection=None):
        return (client or self.client).post(URL, {'selection': selection or self.selection(), 'password': self.password if password is None else password})

    def test_access_is_superuser_only(self):
        anonymous = Client()
        self.assertEqual(anonymous.get(URL).status_code, 302)
        self.assertEqual(anonymous.post(URL, {}).status_code, 302)
        for user, expected in ((self.listener, 302), (self.staff, 403), (self.editor, 403)):
            client = Client()
            client.force_login(user)
            with self.subTest(user=user.username):
                self.assertEqual(client.get(URL).status_code, expected)
                self.assertEqual(self.post(client=client, selection=self.selection(user)).status_code, expected)
        inactive = Client()
        inactive.force_login(self.inactive)
        self.assertNotEqual(inactive.get(URL).status_code, 200)
        self.dispatch_mock.assert_not_called()

    def test_disabled_shows_message_and_no_releases(self):
        with override_settings(VERSUS_UPDATE_ENABLED=False):
            response = self.client.get(URL)
            self.assertContains(response, 'Updates are not available')
            self.assertEqual(self.post().status_code, 409)
        self.list_mock.assert_not_called()
        self.dispatch_mock.assert_not_called()

    def test_get_lists_and_confirms_without_side_effects(self):
        response = self.client.get(URL)
        self.assertContains(response, 'v1.2.3')
        self.assertContains(response, OTHER_SHA)
        response = self.client.get(URL, {'release': '7'})
        self.assertContains(response, SHA)
        self.assertContains(response, 'unavailable during the update')
        self.assertContains(response, 'name="selection"')
        self.assertIn('no-store', response['Cache-Control'])
        self.resolve_mock.assert_called_once_with(7, '')
        self.dispatch_mock.assert_not_called()
        self.assertNotIn(update_views.SESSION_KEY, self.client.session)

    def test_invalid_release_parameter(self):
        for value in ('0', '-1', 'abc', '7;id', '1' * 20, '٣'):
            with self.subTest(value=value):
                self.assertEqual(self.client.get(URL, {'release': value}).status_code, 400)
        self.resolve_mock.assert_not_called()

    def test_github_failure_shown_without_fake_releases(self):
        self.list_mock.side_effect = github.ReleaseSourceError('GitHub could not be reached.')
        response = self.client.get(URL)
        self.assertContains(response, 'GitHub could not be reached.')
        self.assertNotContains(response, 'Review</a>')

    def test_current_version_cannot_be_started(self):
        with override_settings(VERSUS_APP_COMMIT=SHA):
            response = self.client.get(URL, {'release': '7'})
            self.assertContains(response, 'already running')
            self.assertNotContains(response, 'Start update')
            self.assertEqual(self.post().status_code, 409)
        self.dispatch_mock.assert_not_called()

    def test_csrf_required(self):
        client = Client(enforce_csrf_checks=True, REMOTE_ADDR='10.0.0.1')
        client.force_login(self.admin)
        self.assertEqual(self.post(client=client).status_code, 403)
        self.dispatch_mock.assert_not_called()

    def test_success_redirects_to_gateway_status(self):
        response = self.post()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], f'/_update/?operation={OP}')
        self.dispatch_mock.assert_called_once()
        config, op, rid, tag, commit = self.dispatch_mock.call_args.args
        self.assertEqual((op, rid, tag, commit), (OP, 7, 'v1.2.3', SHA))

    def test_retry_of_same_selection_does_not_redispatch(self):
        self.post()
        response = self.post()
        self.assertEqual(response['Location'], f'/_update/?operation={OP}')
        self.assertEqual(self.dispatch_mock.call_count, 1)

    def test_password_required_every_time_and_never_echoed(self):
        for password in ('', 'wrong-password-123'):
            with self.subTest(password=password):
                response = self.post(password=password)
                self.assertEqual(response.status_code, 403)
                self.assertNotContains(response, 'wrong-password-123', status_code=403)
        self.dispatch_mock.assert_not_called()
        self.post()
        self.assertEqual(self.post(password='wrong-password-123').status_code, 403)
        self.assertNotIn('wrong-password-123', json.dumps(dict(self.client.session)))
        self.assertNotIn(self.password, json.dumps(dict(self.client.session)))

    def test_failed_confirmations_lock_out_via_axes(self):
        for _ in range(4):
            self.assertEqual(self.post(password='wrong-password-123').status_code, 403)
        self.assertEqual(AccessAttempt.objects.get(username='root').failures_since_start, 4)
        self.assertEqual(self.post(password='wrong-password-123').status_code, 429)
        self.assertEqual(self.post().status_code, 429)
        self.dispatch_mock.assert_not_called()

    def test_bad_selection_tokens(self):
        bad = [
            'garbage',
            self.selection(user=self.staff),
            signing.dumps({'u': self.admin.pk, 'o': OP, 'r': 7, 't': 'main', 'c': SHA}, salt=update_views.TOKEN_SALT),
            signing.dumps({'u': self.admin.pk, 'o': OP, 'r': 7, 't': 'v1.2.3', 'c': SHA}, salt='other'),
        ]
        for token in bad:
            with self.subTest(token=token):
                self.assertEqual(self.post(selection=token).status_code, 400)
        self.dispatch_mock.assert_not_called()

    def test_selection_expires_after_fifteen_minutes(self):
        token = self.selection()
        with mock.patch('django.core.signing.time.time', return_value=time.time() + 15 * 60 + 5):
            self.assertEqual(self.post(selection=token).status_code, 400)
        self.dispatch_mock.assert_not_called()

    def test_active_update_blocks_new_requests(self):
        self.write_status('building')
        response = self.client.get(URL, {'release': '7'})
        self.assertContains(response, 'already in progress')
        self.assertContains(response, f'/_update/?operation={OP}')
        self.assertEqual(self.post().status_code, 409)
        self.write_status('failed', 'build_failed')
        (self.state / 'maintenance').write_text('')
        # The admission gate refuses the request before the view runs.
        self.assertEqual(self.post().status_code, 503)
        os.remove(self.state / 'maintenance')
        (self.state / 'status.json').write_text('{broken')
        self.assertEqual(self.post().status_code, 409)
        self.dispatch_mock.assert_not_called()
        self.write_status('complete')
        self.assertEqual(self.post().status_code, 302)

    def test_ambiguous_dispatch_shows_status_and_never_resends(self):
        self.dispatch_mock.return_value = update_dispatch.DispatchResult(update_dispatch.UNKNOWN, 'timeout')
        response = self.post()
        self.assertEqual(response.status_code, 202)
        self.assertContains(response, f'/_update/?operation={OP}', status_code=202)
        self.assertContains(response, 'Do not submit again', status_code=202)
        self.assertEqual(self.post()['Location'], f'/_update/?operation={OP}')
        self.assertEqual(self.dispatch_mock.call_count, 1)

    def test_rejected_and_failed_dispatch(self):
        self.dispatch_mock.return_value = update_dispatch.DispatchResult(update_dispatch.REJECTED, 'busy')
        self.assertContains(self.post(), 'refused the update (busy)', status_code=409)
        self.dispatch_mock.return_value = update_dispatch.DispatchResult(update_dispatch.FAILED, 'ssh_unavailable')
        self.assertEqual(self.post(selection=self.selection(op=protocol.new_operation_id())).status_code, 502)

    def test_menu_links_superuser_only(self):
        self.assertContains(self.client.get(reverse('library:dashboard')), 'href="/admin/update/"')
        self.assertContains(self.client.get(reverse('admin:index')), 'href="/admin/update/"')
        for user in (self.staff, self.editor):
            client = Client()
            client.force_login(user)
            with self.subTest(user=user.username):
                self.assertNotContains(client.get(reverse('library:dashboard')), 'href="/admin/update/"')
                self.assertNotContains(client.get(reverse('admin:index')), 'href="/admin/update/"')
