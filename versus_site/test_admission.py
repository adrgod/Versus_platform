"""
Update write gate (admission.lock + maintenance flag) and readiness checks.

The host side is simulated with real flock calls, from other processes where
the cross-process behaviour matters. No real database files, secrets or SSH.
"""

import fcntl
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.core.management import CommandError, call_command
from django.test import Client, TestCase, override_settings

from axes.models import AccessAttempt
from deployment import protocol
from library import enrichment_service, scan_service
from library.services import tag_writer
from library.testing import make_editor
from versus_site.update import admission, readiness

OP = '3f2504e0-4f89-41d3-9a0c-0305e82c3301'
OTHER_OP = '9b2c1a7e-0d3f-4c55-8e21-6f7a1b2c3d4e'
SHA = 'c' * 40
READY = '/_update/ready'

HOST_HOLDER = textwrap.dedent('''
    import fcntl, os, sys
    fd = os.open(sys.argv[1], os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_EX)
    sys.stdout.write('locked\\n'); sys.stdout.flush()
    sys.stdin.readline()
''')

HOST_TRY = textwrap.dedent('''
    import fcntl, os, sys
    fd = os.open(sys.argv[1], os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print('busy')
    else:
        print('free')
''')


class GateMixin:
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory(prefix='versus-gate-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.state = self.root / 'state'
        self.state.mkdir()
        self.lock = self.state / protocol.ADMISSION_LOCK_FILE
        self.lock.write_bytes(b'')
        self.lock.chmod(0o644)
        override = override_settings(VERSUS_UPDATE_STATE_DIR=str(self.state))
        override.enable()
        self.addCleanup(override.disable)

    def maintenance(self, on=True):
        flag = self.state / protocol.MAINTENANCE_FILE
        if on:
            flag.write_text('1\n')
        elif flag.exists():
            flag.unlink()

    def host_state(self):
        """'busy' or 'free': whether another process could take LOCK_EX now."""
        out = subprocess.run([sys.executable, '-c', HOST_TRY, str(self.lock)],
                             capture_output=True, text=True, timeout=30, check=True)
        return out.stdout.strip()

    def host_holds(self):
        proc = subprocess.Popen([sys.executable, '-c', HOST_HOLDER, str(self.lock)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(proc.wait, 30)
        self.addCleanup(proc.stdin.close)
        self.assertEqual(proc.stdout.readline().strip(), 'locked')
        return proc


class AdmissionTests(GateMixin, TestCase):
    def test_no_state_dir_means_no_gate(self):
        with override_settings(VERSUS_UPDATE_STATE_DIR=''):
            self.assertIsNone(admission.acquire())
            with admission.hold():
                pass

    def test_missing_or_unsafe_lock_fails_closed(self):
        self.lock.unlink()
        with self.assertRaises(admission.UpdateInProgress):
            admission.acquire()
        self.lock.mkdir()
        with self.assertRaises(admission.UpdateInProgress):
            admission.acquire()
        self.lock.rmdir()
        os.symlink(self.root / 'elsewhere', self.lock)
        (self.root / 'elsewhere').write_bytes(b'')
        with self.assertRaises(admission.UpdateInProgress):
            admission.acquire()

    def test_shared_lock_blocks_host_until_released(self):
        fd = admission.acquire()
        self.assertEqual(self.host_state(), 'busy')
        nested = admission.acquire()  # same process, separate description: fine
        admission.release(fd)
        self.assertEqual(self.host_state(), 'busy')
        admission.release(nested)
        self.assertEqual(self.host_state(), 'free')

    def test_maintenance_flag_rejects_and_releases(self):
        self.maintenance()
        with self.assertRaises(admission.UpdateInProgress):
            admission.acquire()
        self.assertEqual(self.host_state(), 'free')

    def test_host_exclusive_lock_rejects_within_bound(self):
        proc = self.host_holds()
        started = time.monotonic()
        with self.assertRaises(admission.UpdateInProgress):
            admission.acquire()
        self.assertLess(time.monotonic() - started, 2)
        proc.stdin.write('\n')
        proc.stdin.flush()
        proc.wait(30)
        admission.release(admission.acquire())

    def test_flag_set_after_admission_waits_for_drain(self):
        # Host protocol: create flag, then LOCK_EX. An admission that already
        # passed the flag check keeps the host waiting; new ones are refused.
        fd = admission.acquire()
        self.maintenance()
        self.assertEqual(self.host_state(), 'busy')
        with self.assertRaises(admission.UpdateInProgress):
            admission.acquire()
        admission.release(fd)
        self.assertEqual(self.host_state(), 'free')

    def test_concurrent_threads_never_admitted_after_freeze(self):
        admitted_after, stop = [], threading.Event()
        frozen = threading.Event()

        def client():
            while not stop.is_set():
                was_frozen = frozen.is_set()
                try:
                    fd = admission.acquire()
                except admission.UpdateInProgress:
                    continue
                if was_frozen:
                    admitted_after.append(True)
                admission.release(fd)

        threads = [threading.Thread(target=client) for _ in range(4)]
        for thread in threads:
            thread.start()
        time.sleep(0.05)
        self.maintenance()
        frozen.set()
        fd = os.open(self.lock, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)  # drains in-flight admissions
            time.sleep(0.05)
        finally:
            stop.set()
            for thread in threads:
                thread.join(10)
            os.close(fd)
        self.assertEqual(admitted_after, [])


class MiddlewareTests(GateMixin, TestCase):
    def test_maintenance_response_is_small_json_503(self):
        self.maintenance()
        response = Client().get('/')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response['Retry-After'], '30')
        self.assertEqual(response['Content-Type'], 'application/json')
        self.assertEqual(response.json(), {'error': 'maintenance', 'status_url': '/_update/'})

    def test_denied_login_has_no_side_effects(self):
        get_user_model().objects.create_user('alice', password='correct-horse-1')
        self.maintenance()
        client = Client(enforce_csrf_checks=False)
        response = client.post('/accounts/login/', {'username': 'alice', 'password': 'wrong'})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(AccessAttempt.objects.count(), 0)
        self.assertEqual(Session.objects.count(), 0)
        self.assertNotIn('sessionid', response.cookies)
        self.assertNotIn('csrftoken', response.cookies)

    def test_missing_lock_fails_closed(self):
        self.lock.unlink()
        self.assertEqual(Client().get('/accounts/login/').status_code, 503)

    def test_request_holds_lock_for_its_duration(self):
        seen = []
        user = make_editor(get_user_model().objects.create_user('ed', password='pw-123456789'))
        client = Client()
        client.force_login(user)
        with mock.patch('library.views.start_scan', side_effect=lambda folder: seen.append(self.host_state())):
            client.post('/refresh/')
        self.assertEqual(seen, ['busy'])
        self.assertEqual(self.host_state(), 'free')

    def test_ready_path_bypasses_gate_only_for_exact_safe_requests(self):
        self.maintenance()
        self.lock.unlink()  # even an unusable gate does not block the probe
        self.assertEqual(Client().get(READY, {'operation': OP}).status_code, 503)
        self.assertEqual(Client().get(READY, {'operation': OP}).json(), {'ready': False})
        self.assertEqual(Client().post(READY, {'operation': OP}).json()['error'], 'maintenance')
        self.assertEqual(Client().get(READY + '/').json().get('error'), 'maintenance')

    def test_job_refused_mid_request_returns_503_not_500(self):
        user = make_editor(get_user_model().objects.create_user('ed', password='pw-123456789'))
        client = Client(raise_request_exception=False)
        client.force_login(user)
        real = enrichment_service.start_job

        def freeze_then_start(kind, **options):
            self.maintenance()  # the host froze while this request was in flight
            return real(kind, **options)

        with mock.patch('library.views.enrichment_service.start_job', side_effect=freeze_then_start):
            response = client.post('/quality/completeness/fill/')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['error'], 'maintenance')
        self.assertFalse(enrichment_service._lock.locked())
        self.assertIsNone(enrichment_service.running_job())
        self.assertEqual(self.host_state(), 'free')


class BackgroundJobTests(GateMixin, TestCase):
    def setUp(self):
        super().setUp()
        jobs = dict(enrichment_service._jobs)
        self.addCleanup(lambda: (enrichment_service._jobs.clear(), enrichment_service._jobs.update(jobs)))
        self.addCleanup(tag_writer._jobs.clear)

    def assert_all_released(self):
        self.assertFalse(enrichment_service._lock.locked())
        self.assertFalse(scan_service.is_importing())
        self.assertEqual(self.host_state(), 'free')

    def test_refused_starts_leave_no_state(self):
        self.maintenance()
        before = dict(enrichment_service._jobs)
        with self.assertRaises(admission.UpdateInProgress):
            enrichment_service.start_job('fill')
        self.assertEqual(enrichment_service._jobs, before)
        with self.assertRaises(admission.UpdateInProgress):
            scan_service.start_scan(str(self.root))
        with self.assertRaises(admission.UpdateInProgress):
            tag_writer.start_batch_write(date(2026, 1, 2))
        self.assertIsNone(tag_writer.get_job(date(2026, 1, 2)))
        with self.assertRaises(admission.UpdateInProgress):
            scan_service.read_local_tags(album_ids=[1])
        self.assert_all_released()

    def test_thread_start_failure_releases_everything(self):
        with mock.patch('threading.Thread.start', side_effect=RuntimeError('no threads')):
            for start in (lambda: enrichment_service.start_job('fill'),
                          lambda: tag_writer.start_batch_write(date(2026, 1, 2))):
                with self.assertRaises(RuntimeError):
                    start()
            with mock.patch('library.scan_service.repository.resolve_allowed_folder', return_value=self.root):
                with self.assertRaises(RuntimeError):
                    scan_service.start_scan(str(self.root))
        self.assertIsNone(tag_writer.get_job(date(2026, 1, 2)))
        self.assert_all_released()

    def test_folder_error_releases_scan_admission(self):
        with mock.patch('library.scan_service.repository.resolve_allowed_folder', side_effect=ValueError('bad')):
            with self.assertRaises(ValueError):
                scan_service.start_scan('/nope')
        self.assert_all_released()

    def test_worker_holds_admission_for_its_whole_life(self):
        go = threading.Event()

        def runner(progress, should_stop, **options):
            go.wait(10)
            return enrichment_service.RUNNERS['fill'][1]()

        with mock.patch.dict(enrichment_service.RUNNERS, {'fill': (runner, enrichment_service.RUNNERS['fill'][1])}):
            self.assertTrue(enrichment_service.start_job('fill'))
            self.maintenance()  # a freeze now must wait for the running job
            self.assertEqual(self.host_state(), 'busy')
            go.set()
            for _ in range(200):
                if not enrichment_service._lock.locked():
                    break
                time.sleep(0.02)
        self.maintenance(False)
        self.assert_all_released()

    def test_failing_workers_release(self):
        def boom(*args, **kwargs):
            raise RuntimeError('boom')

        with mock.patch.dict(enrichment_service.RUNNERS, {'fill': (boom, enrichment_service.RUNNERS['fill'][1])}), \
                mock.patch('library.scan_service.repository.resolve_allowed_folder', return_value=self.root), \
                mock.patch('library.scan_service.scan_library', side_effect=boom), \
                mock.patch('library.services.tag_writer.batch_files', side_effect=boom), \
                mock.patch('threading.excepthook'):  # the scan worker re-raises by design
            self.assertTrue(enrichment_service.start_job('fill'))
            self.assertTrue(scan_service.start_scan(str(self.root)))
            self.assertTrue(tag_writer.start_batch_write(date(2026, 1, 2)))
            for _ in range(200):
                if not (enrichment_service._lock.locked() or scan_service.is_importing()
                        or tag_writer.get_job(date(2026, 1, 2)).running):
                    break
                time.sleep(0.02)
            time.sleep(0.05)
        self.assert_all_released()


class CommandGateTests(GateMixin, TestCase):
    def test_writing_commands_refused_during_maintenance(self):
        self.maintenance()
        for args in (('enrich_library',), ('enrich_notes',),
                     ('import_music', str(self.root), '--model', 'library.Track')):
            with self.subTest(args=args[0]), self.assertRaises(CommandError):
                call_command(*args, stdout=io.StringIO(), stderr=io.StringIO())
        self.assertEqual(self.host_state(), 'free')

    def test_command_holds_gate_while_running(self):
        seen = []
        with mock.patch('library.management.commands.enrich_library.enrich_library',
                        side_effect=lambda *args, **kwargs: seen.append(self.host_state()) or mock.MagicMock(errors=[])):
            call_command('enrich_library', stdout=io.StringIO(), stderr=io.StringIO())
        self.assertEqual(seen, ['busy'])
        self.assertEqual(self.host_state(), 'free')


class ReadinessMixin(GateMixin):
    def setUp(self):
        super().setUp()
        static = self.root / 'static'
        (static / 'library').mkdir(parents=True)
        (static / 'library' / 'library.css').write_text('body{}')
        self.css = static / 'library' / 'library.css'
        (self.state / protocol.TARGET_FILE).write_bytes(protocol.build_target(OP, SHA))
        override = override_settings(STATIC_ROOT=str(static), VERSUS_APP_COMMIT=SHA)
        override.enable()
        self.addCleanup(override.disable)
        self.maintenance()  # readiness runs while the host still holds maintenance

    def write_status(self, phase, operation_id=OP):
        now = datetime.now(timezone.utc)
        (self.state / protocol.STATUS_FILE).write_bytes(protocol.build_status(operation_id, phase, now, now))


class ReadinessCommandTests(ReadinessMixin, TestCase):
    def run_command(self, commit=SHA, operation=OP):
        out, err = io.StringIO(), io.StringIO()
        try:
            call_command('update_readiness', '--commit', commit, '--operation', operation, stdout=out, stderr=err)
        except CommandError as exc:
            return None, str(exc), out.getvalue()
        return json.loads(out.getvalue()), None, out.getvalue()

    def test_ready_prints_exact_contract(self):
        obj, error, raw = self.run_command()
        self.assertIsNone(error)
        self.assertEqual(obj, {'ready': True, 'commit': SHA, 'operation_id': OP})
        self.assertEqual(raw.count('\n'), 1)

    def assert_not_ready(self, code, **kwargs):
        obj, error, raw = self.run_command(**kwargs)
        self.assertIsNone(obj)
        self.assertEqual(error, code)
        self.assertEqual(raw, '')

    def test_argument_validation(self):
        for commit, operation in (('C' * 40, OP), ('c' * 39, OP), (SHA, OP.upper()), (SHA, 'x; id')):
            with self.subTest(commit=commit, operation=operation):
                self.assert_not_ready('invalid_arguments', commit=commit, operation=operation)

    def test_failures(self):
        self.assert_not_ready('commit_mismatch', commit='d' * 40)
        self.assert_not_ready('target_mismatch', operation=OTHER_OP)
        with override_settings(VERSUS_APP_COMMIT=''):
            self.assert_not_ready('commit_unknown')
        with override_settings(VERSUS_UPDATE_STATE_DIR=''):
            self.assert_not_ready('state_unavailable')
        with mock.patch('django.db.migrations.executor.MigrationExecutor.migration_plan', return_value=[('m', False)]):
            self.assert_not_ready('migrations_pending')
        with mock.patch('versus_site.update.readiness.connection.cursor', side_effect=RuntimeError('/secret/path')):
            self.assert_not_ready('database_unavailable')
        self.css.unlink()
        self.assert_not_ready('static_missing')
        (self.state / protocol.TARGET_FILE).write_text('{bad')
        self.assert_not_ready('target_invalid')
        (self.state / protocol.TARGET_FILE).unlink()
        self.assert_not_ready('target_mismatch')

    def test_unexpected_error_is_sanitized(self):
        with mock.patch('versus_site.update.readiness.check', side_effect=KeyError('/secret/path')):
            self.assert_not_ready('check_failed')


class ReadyEndpointTests(ReadinessMixin, TestCase):
    def test_complete_and_healthy(self):
        self.write_status('complete')
        for method in ('get', 'head'):
            response = getattr(Client(), method)(READY, {'operation': OP})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response['Cache-Control'], 'no-store')
        response = Client().get(READY, {'operation': OP})
        self.assertEqual(response.json(), {'ready': True, 'operation_id': OP})
        self.assertNotIn(SHA, response.content.decode())

    def test_not_ready_reveals_nothing(self):
        cases = [('checking', OP, {}), ('complete', OTHER_OP, {}), ('failed', OP, {})]
        for phase, status_op, extra in cases:
            with self.subTest(phase=phase, status_op=status_op):
                self.write_status(phase, status_op)
                response = Client().get(READY, {'operation': OP})
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json(), {'ready': False})
        self.write_status('complete')
        with override_settings(VERSUS_APP_COMMIT='d' * 40):
            self.assertEqual(Client().get(READY, {'operation': OP}).status_code, 503)
        self.css.unlink()
        self.assertEqual(Client().get(READY, {'operation': OP}).json(), {'ready': False})

    def test_query_validation(self):
        self.write_status('complete')
        for query in ({}, {'operation': OP.upper()}, {'operation': 'nope'}, {'operation': OP, 'x': '1'}):
            with self.subTest(query=query):
                response = Client().get(READY, query)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json(), {'ready': False})

    def test_post_is_gated(self):
        self.write_status('complete')
        self.maintenance(False)
        self.assertEqual(Client().post(READY, {'operation': OP}).status_code, 405)
