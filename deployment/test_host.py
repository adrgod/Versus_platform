"""
Tests for the NAS host helper. Standard library only; Docker, git, SSH and
GitHub are mocked. Run with ``python -m unittest deployment.test_host``.
"""

import fcntl
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from deployment import host, protocol

OP = '3f2504e0-4f89-41d3-9a0c-0305e82c3301'
OP2 = '9b2c1d4e-5f60-4a71-8b92-a3b4c5d6e7f8'
COMMIT = 'a' * 40
OLD_ID = 'b' * 64
NEW_ID = 'c' * 64
OLD_IMAGE = 'sha256:' + 'd' * 64
NEW_IMAGE = 'sha256:' + 'e' * 64
NEW_REF = f'versus-update:{COMMIT}-' + OP.replace('-', '')
REQUEST = {'operation_id': OP, 'release_id': 42, 'tag': 'v1.2.3', 'commit': COMMIT}
UIDS = frozenset({0, os.getuid()})


def clock():
    return datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)


class Env(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp())
        os.chmod(self.root, 0o755)
        self.addCleanup(shutil.rmtree, self.root, True)
        for name in ('deploy', 'state', 'bin'):
            os.mkdir(self.path(name), 0o755)
        os.mkdir(self.path('private'), 0o700)
        for name in ('bin/docker', 'bin/git'):
            self.write(name, b'#!/bin/sh\n', 0o755)
        self.write('deploy/compose.yaml', b'services: {}\n')
        self.write('deploy/.env', b'X=1\n', 0o600)
        self.raw = {
            'repository': protocol.REPOSITORY, 'docker': self.path('bin/docker'), 'git': self.path('bin/git'),
            'compose_file': self.path('deploy/compose.yaml'), 'env_file': self.path('deploy/.env'),
            'project_dir': self.path('deploy'), 'project_name': 'versus', 'app_service': 'app',
            'app_volume': 'versus_app_data', 'state_dir': self.path('state'),
            'private_dir': self.path('private'), 'backup_retention': 2, 'readiness_interval_seconds': 1,
            'start_timeout_seconds': 3, 'admission_timeout_seconds': 1,
        }
        self.cfg = host.validate_config(dict(self.raw), UIDS)

    def path(self, name):
        return os.path.join(self.root, name)

    def write(self, name, data, mode=0o644):
        with open(self.path(name), 'wb') as handle:
            handle.write(data)
        os.chmod(self.path(name), mode)


class ConfigTests(Env):
    def test_valid_and_defaults(self):
        self.assertEqual(self.cfg['volume_mount'], '/app/db')
        self.assertEqual(self.cfg['test_labels'], list(host.DEFAULT_TEST_LABELS))

    def test_example_config_matches_schema(self):
        with open(os.path.join(os.path.dirname(host.__file__), 'versus-update.example.json')) as handle:
            example = json.load(handle)
        self.assertEqual(set(example), set(host.CONFIG_SCHEMA))

    def reject(self, **changes):
        raw = dict(self.raw, **changes)
        with self.assertRaises(host.HostError) as ctx:
            host.validate_config(raw, UIDS)
        self.assertEqual(ctx.exception.code, 'config_error')

    def test_rejections(self):
        self.reject(repository='evil/repo')
        self.reject(extra='x')
        self.reject(project_name='Bad Name')
        self.reject(app_volume='a,b')
        self.reject(db_filename='../db')
        self.reject(volume_mount='/')
        self.reject(backup_retention=0)
        self.reject(backup_retention=True)
        self.reject(test_labels=['library; rm -rf /'])
        self.reject(test_labels=[])
        self.reject(build_timeout_seconds=0)
        self.reject(compose_file='relative.yaml')
        self.reject(compose_file=self.path('deploy/../deploy/compose.yaml'))
        self.reject(state_dir=self.path('private'))
        self.reject(private_dir=self.path('state'))  # not 0700
        raw = dict(self.raw)
        del raw['docker']
        with self.assertRaises(host.HostError):
            host.validate_config(raw, UIDS)

    def test_symlink_and_permissions(self):
        os.symlink(self.path('deploy'), self.path('link'))
        self.reject(project_dir=self.path('link'))
        self.reject(compose_file=self.path('link/compose.yaml'))
        os.chmod(self.path('deploy/compose.yaml'), 0o666)
        self.reject()
        os.chmod(self.path('deploy/compose.yaml'), 0o644)
        os.chmod(self.path('deploy'), 0o777)
        self.reject()
        os.chmod(self.path('deploy'), 0o755)

    def test_untrusted_owner(self):
        with self.assertRaises(host.HostError):
            host.validate_config(dict(self.raw), frozenset({0}) if os.getuid() else frozenset({12345}))

    def test_load_config_file_and_token(self):
        self.write('cfg.json', json.dumps(self.raw).encode(), 0o600)
        self.assertEqual(host.load_config(self.path('cfg.json'), UIDS)['project_name'], 'versus')
        os.chmod(self.path('cfg.json'), 0o644)  # root config must be 0600
        with self.assertRaises(host.HostError):
            host.load_config(self.path('cfg.json'), UIDS)
        self.write('cfg.json', b'{"repository": NaN}', 0o600)
        with self.assertRaises(host.HostError):
            host.load_config(self.path('cfg.json'), UIDS)
        self.write('token', b'ghp_' + b'x' * 36 + b'\n', 0o600)
        cfg = host.validate_config(dict(self.raw, github_token_file=self.path('token')), UIDS)
        self.assertEqual(host.read_token(cfg, UIDS), 'ghp_' + 'x' * 36)
        os.chmod(self.path('token'), 0o644)
        self.reject(github_token_file=self.path('token'))


class GitEnvTests(unittest.TestCase):
    def test_isolated_and_token_not_in_argv_or_url(self):
        env = host.git_env('/tmp/h', 'ghp_secret_token_value_123')
        self.assertEqual(env['GIT_CONFIG_GLOBAL'], os.devnull)
        self.assertEqual(env['GIT_CONFIG_NOSYSTEM'], '1')
        self.assertEqual(env['GIT_TERMINAL_PROMPT'], '0')
        pairs = {env[f'GIT_CONFIG_KEY_{i}']: env[f'GIT_CONFIG_VALUE_{i}'] for i in range(int(env['GIT_CONFIG_COUNT']))}
        self.assertEqual(pairs['core.hooksPath'], os.devnull)
        self.assertEqual(pairs['submodule.recurse'], 'false')
        self.assertTrue(pairs['http.https://github.com/.extraheader'].startswith('Authorization: Basic '))
        self.assertNotIn('ghp_secret', ''.join(pairs.values()))
        self.assertNotIn('@', host.REPO_URL)
        self.assertNotIn('extraheader', ' '.join(host.git_env('/h', None)))


class FakeGitHub:
    def __init__(self, release=None, ref=None, tags=None, error=None):
        self.release = release if release is not None else {
            'id': 42, 'draft': False, 'prerelease': False, 'tag_name': 'v1.2.3'}
        self.ref = ref if ref is not None else {'object': {'type': 'commit', 'sha': COMMIT}}
        self.tags = tags or {}
        self.error = error
        self.calls = []

    def get(self, path):
        self.calls.append(path)
        if self.error:
            raise self.error
        if path.startswith('/releases/'):
            return self.release
        if path.startswith('/git/ref/tags/'):
            return self.ref
        return self.tags[path.rsplit('/', 1)[1]]


class ReleaseTests(unittest.TestCase):
    def code(self, github):
        with self.assertRaises(host.HostError) as ctx:
            host.resolve_release(github, REQUEST)
        return ctx.exception.code

    def test_ok_and_annotated(self):
        self.assertEqual(host.resolve_release(FakeGitHub(), REQUEST), COMMIT)
        annotated = FakeGitHub(ref={'object': {'type': 'tag', 'sha': 'f' * 40}},
                               tags={'f' * 40: {'object': {'type': 'commit', 'sha': COMMIT}}})
        self.assertEqual(host.resolve_release(annotated, REQUEST), COMMIT)

    def test_rejections(self):
        base = {'id': 42, 'draft': False, 'prerelease': False, 'tag_name': 'v1.2.3'}
        self.assertEqual(self.code(FakeGitHub(release=dict(base, draft=True))), 'release_invalid')
        self.assertEqual(self.code(FakeGitHub(release=dict(base, prerelease=True))), 'release_invalid')
        self.assertEqual(self.code(FakeGitHub(release=dict(base, id=43))), 'release_invalid')
        self.assertEqual(self.code(FakeGitHub(release=dict(base, tag_name='v1.2.4'))), 'release_mismatch')
        self.assertEqual(self.code(FakeGitHub(release=dict(base, tag_name='main'))), 'release_invalid')
        self.assertEqual(self.code(FakeGitHub(ref={'object': {'type': 'commit', 'sha': 'b' * 40}})), 'release_mismatch')
        self.assertEqual(self.code(FakeGitHub(ref={'object': {'type': 'tree', 'sha': COMMIT}})), 'release_invalid')
        self.assertEqual(self.code(FakeGitHub(error=host.HostError('github_unavailable'))), 'github_unavailable')

    def test_no_redirect_and_auth_unredirected(self):
        client = host.GitHub('tok')
        handlers = [type(h).__name__ for h in client.opener.handlers]
        self.assertIn('_NoRedirect', handlers)


class EntryTests(Env):
    def setUp(self):
        super().setUp()
        self.write('cfg.json', json.dumps(self.raw).encode(), 0o600)
        self.spawned = []

    def spawn(self, operation_id, lock_fd):
        probe = os.open(os.path.join(self.cfg['private_dir'], 'deploy.lock'), os.O_RDONLY)
        try:
            self.assertFalse(host.try_lock(probe), 'lock must be held while spawning')
        finally:
            os.close(probe)
        self.spawned.append(operation_id)

    def call(self, body, command='versus-update', euid=0, github=None):
        read_fd, write_fd = os.pipe()
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        os.write(write_fd, body)
        os.close(write_fd)
        out = io.BytesIO()
        try:
            host.entry(read_fd, out, {'SSH_ORIGINAL_COMMAND': command} if command else {},
                       self.path('cfg.json'), UIDS, lambda token: github or FakeGitHub(), self.spawn, euid)
        finally:
            os.close(read_fd)
        return json.loads(out.getvalue())

    def test_accept_then_idempotent_replay(self):
        self.assertEqual(self.call(REQUEST), {'operation_id': OP, 'accepted': True})
        self.assertEqual(self.spawned, [OP])
        status = protocol.read_status(self.cfg['state_dir'])
        self.assertEqual((status['operation_id'], status['phase']), (OP, 'accepted'))
        self.assertEqual(self.call(REQUEST)['accepted'], True)
        self.assertEqual(self.spawned, [OP])  # never relaunched
        changed = dict(REQUEST, release_id=43)
        self.assertEqual(self.call(changed)['error_code'], 'operation_conflict')
        mode = os.stat(os.path.join(self.cfg['private_dir'], 'operations', OP + '.json')).st_mode
        self.assertEqual(mode & 0o777, 0o600)

    def test_rejects_bad_invocations(self):
        self.assertEqual(self.call(REQUEST, command='versus-update; id')['error_code'], 'invalid_command')
        self.assertEqual(self.call(REQUEST, command=None)['error_code'], 'invalid_command')
        self.assertEqual(self.call(REQUEST, euid=1000)['error_code'], 'not_root')
        self.assertEqual(self.call(b'x' * 2000)['error_code'], 'invalid_request')
        self.assertEqual(self.call(b'not json')['error_code'], 'invalid_request')
        self.assertEqual(self.call(dict(REQUEST, repo='x'))['error_code'], 'invalid_request')
        self.assertEqual(self.call(dict(REQUEST, tag='v1.2.3;rm'))['error_code'], 'invalid_request')
        self.assertEqual(self.call(dict(REQUEST, commit='HEAD'))['error_code'], 'invalid_request')
        bad = self.call(dict(REQUEST, tag='v9.9.9'))
        self.assertEqual((bad['operation_id'], bad['error_code']), (OP, 'release_mismatch'))
        self.assertEqual(self.spawned, [])

    def test_stdin_timeout(self):
        read_fd, write_fd = os.pipe()
        try:
            with self.assertRaises(host.HostError):
                host.read_stdin_bounded(read_fd, timeout=0.2)
        finally:
            os.close(read_fd)
            os.close(write_fd)

    def test_busy_when_lock_held(self):
        fd, _ = host.open_deploy_lock(self.cfg['private_dir'])
        child = subprocess.Popen([sys.executable, '-c', 'import fcntl,os,sys,time;'
                                  'fd=os.open(sys.argv[1],os.O_RDWR);fcntl.flock(fd,fcntl.LOCK_EX);'
                                  'print("L",flush=True);time.sleep(30)',
                                  os.path.join(self.cfg['private_dir'], 'deploy.lock')], stdout=subprocess.PIPE)
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        child.stdout.readline()
        os.close(fd)
        self.assertEqual(self.call(REQUEST)['error_code'], 'busy')
        self.assertEqual(self.call(dict(REQUEST, operation_id=OP2))['error_code'], 'busy')

    def test_stale_jobs_marked_not_rerun(self):
        state = host.State(self.cfg, clock)
        op = dict(REQUEST, operation_id=OP2, created_at='2026-12-01T11:00:00Z', phase='building')
        state.write_op(op)
        state.write_status(op, 'building')
        self.assertTrue(self.call(REQUEST)['accepted'])  # safe phase: marked failed, new op allowed
        self.assertEqual(state.read_op(OP2)['error_code'], 'interrupted')

    def test_stale_unsafe_requires_recovery(self):
        state = host.State(self.cfg, clock)
        op = dict(REQUEST, operation_id=OP2, created_at='2026-12-01T11:00:00Z', phase='replacing',
                  maintenance_set=True)
        state.write_op(op)
        state.write_status(op, 'replacing')
        self.assertEqual(self.call(REQUEST)['error_code'], 'recovery_required')
        self.assertEqual(protocol.read_status(self.cfg['state_dir'])['phase'], 'recovery_required')
        self.assertEqual(self.call(dict(REQUEST))['error_code'], 'recovery_required')
        self.assertEqual(self.spawned, [])

    def test_launch_failure(self):
        def broken(*args):
            raise host.HostError('launch_failed')
        self.spawn = broken
        self.assertEqual(self.call(REQUEST)['error_code'], 'launch_failed')
        self.assertEqual(protocol.read_status(self.cfg['state_dir'])['error_code'], 'launch_failed')


class LockTests(Env):
    def test_holds_lock(self):
        fd, path = host.open_deploy_lock(self.cfg['private_dir'])
        self.assertFalse(host.holds_lock(fd, path))
        self.assertTrue(host.try_lock(fd))
        self.assertTrue(host.holds_lock(fd, path))
        os.close(fd)

    def test_real_worker_spawn_signals_ready_and_keeps_lock(self):
        # Exercise only the detach handshake: a tiny stand-in worker.
        fd, path = host.open_deploy_lock(self.cfg['private_dir'])
        self.assertTrue(host.try_lock(fd))
        script = self.path('w.py')
        self.write(script.rsplit('/', 1)[1], (
            b'import os,sys,time\nos.write(int(sys.argv[-1]), b"R")\ntime.sleep(2)\n'))
        host.spawn_worker(OP, fd, script=script)
        os.close(fd)
        probe = os.open(path, os.O_RDONLY)
        self.assertFalse(host.try_lock(probe), 'worker inherited the lock')
        os.close(probe)


class FakeRunner:
    """Scripted docker/git: ``fail`` maps a step name to a failing Result."""

    def __init__(self, cfg, fail=(), ready_after=0, busy=False, timeout=(), linger=(), move_tag_after=None):
        self.cfg = cfg
        # After this many `image inspect` calls the tag resolves elsewhere.
        self.move_tag_after = move_tag_after
        self.image_inspects = 0
        self.fail = set(fail)
        self.timeout = set(timeout)
        self.linger = set(linger)  # helper names `docker rm` cannot remove
        self.calls = []
        self.notes = []
        self.ready_after = ready_after
        self.running = {OLD_ID: True, NEW_ID: False}
        self.up = False
        self.helpers = set()

    def note(self, text):
        self.notes.append(text)

    def step(self, argv):
        if argv[0] == self.cfg['git']:
            return 'git-' + next(a for a in argv[1:] if a in ('init', 'fetch', 'rev-parse', 'checkout'))
        rest = argv[1:]
        if rest[0] == 'compose':
            return 'compose-' + next(a for a in rest if a in ('ps', 'stop', 'up', 'exec'))
        if rest[0] == 'run':
            return 'backup' if '/source' in ' '.join(rest) else 'test'
        if rest[0] == 'build':
            return 'build'
        if rest[:2] == ['container', 'inspect'] and argv[-1].startswith(host.IMAGE_REPOSITORY + '-'):
            return 'helper-inspect'
        return ' '.join(rest[:2])

    def run(self, argv, env, timeout, cwd=None, tick=None, redact=(), log=True):
        assert isinstance(argv, list) and all(isinstance(a, str) for a in argv)
        name = self.step(argv)
        self.calls.append((name, argv, env, log))
        if tick:
            tick()
        if name in ('test', 'backup'):
            self.helpers.add(argv[argv.index('--name') + 1])
        if name in self.timeout:
            return host.Result(-9, b'', timed_out=True)
        if name in self.fail:
            return host.Result(1, b'')
        if name == 'git-init':
            os.makedirs(os.path.join(argv[-1], '.git'))
        elif name == 'git-rev-parse':
            return host.Result(0, (COMMIT + '\n').encode())
        elif name == 'git-checkout':
            src = argv[2]
            with open(os.path.join(src, 'Dockerfile'), 'w') as handle:
                handle.write('FROM scratch\n')
        elif name == 'image inspect':
            self.image_inspects += 1
            moved = self.move_tag_after is not None and self.image_inspects > self.move_tag_after
            return host.Result(0, json.dumps(OLD_IMAGE if moved else NEW_IMAGE).encode())
        elif name == 'compose-ps':
            return host.Result(0, ((NEW_ID if self.up else OLD_ID) + '\n').encode())
        elif name == 'container inspect':
            assert argv[argv.index('--format') + 1] == host.INSPECT_FORMAT and not log
            cid = argv[-1]
            image = NEW_IMAGE if cid == NEW_ID else OLD_IMAGE
            return host.Result(0, json.dumps({
                'Image': image, 'Running': self.running[cid],
                'Labels': {'com.docker.compose.project': 'versus',
                           'com.docker.compose.service': 'app',
                           'org.opencontainers.image.revision': 'f' * 40},
                'Mounts': [{'Type': 'volume', 'Name': 'versus_app_data', 'Destination': '/app/db'}],
            }).encode())
        elif name == 'rm --force':
            if argv[-1] not in self.linger:
                self.helpers.discard(argv[-1])
        elif name == 'helper-inspect':
            return host.Result(0 if argv[-1] in self.helpers else 1, b'')
        elif name == 'volume inspect':
            return host.Result(0, json.dumps({'com.docker.compose.project': 'versus'}).encode())
        elif name == 'compose-stop':
            self.running[NEW_ID if self.up else OLD_ID] = False
        elif name == 'start ' + OLD_ID:
            self.running[OLD_ID] = True
        elif name == 'backup':
            directory = next(a for a in argv if a.startswith('type=bind')).split('src=')[1].split(',')[0]
            with open(os.path.join(directory, 'db.sqlite3'), 'wb') as handle:
                handle.write(b'db')
            return host.Result(0, b'{"integrity": "ok", "sha256": "00", "size": 2}\n')
        elif name == 'compose-up':
            self.up = True
            self.running[NEW_ID] = True
        elif name == 'compose-exec':
            if self.ready_after > 0:
                self.ready_after -= 1
                return host.Result(1, b'')
            return host.Result(0, json.dumps({'ready': True, 'commit': COMMIT, 'operation_id': OP}).encode())
        return host.Result(0, b'')


class DeploymentTests(Env):
    def setUp(self):
        super().setUp()
        self.state = host.State(self.cfg, clock)
        op = dict(REQUEST, created_at='2026-12-01T12:00:00Z', phase='accepted')
        self.state.write_op(op)
        self.state.admission_lock_path()
        self.ticks = [0.0]

    def monotonic(self):
        return self.ticks[0]

    def sleep(self, seconds):
        self.ticks[0] += seconds

    def deploy(self, patch=None, **kwargs):
        runner = FakeRunner(self.cfg, **kwargs)
        deployment = host.Deployment(self.cfg, OP, runner, clock, self.sleep, self.monotonic, UIDS)
        if patch:
            patch(deployment)
        self.outcome = deployment.execute()
        return runner, protocol.read_status(self.cfg['state_dir']), self.state.read_op(OP)

    def env_text(self):
        with open(self.cfg['env_file']) as handle:
            return handle.read()

    def names(self, runner):
        return [c[0] for c in runner.calls]

    def maintenance(self):
        return os.path.exists(os.path.join(self.cfg['state_dir'], protocol.MAINTENANCE_FILE))

    def test_success(self):
        runner, status, op = self.deploy()
        self.assertEqual(status['phase'], 'complete')
        self.assertFalse(self.maintenance())
        self.assertEqual(protocol.read_target(self.cfg['state_dir']), {'operation_id': OP, 'commit': COMMIT})
        names = self.names(runner)
        self.assertLess(names.index('test'), names.index('compose-stop'))
        self.assertLess(names.index('compose-stop'), names.index('backup'))
        self.assertLess(names.index('backup'), names.index('compose-up'))
        self.assertEqual(names[-3:], ['update --restart', 'container inspect', 'image inspect'])
        self.assertIn('update --restart', names[:names.index('compose-stop')])
        self.assertEqual(op['previous_image_id'], OLD_IMAGE)
        self.assertEqual(op['previous_commit'], 'f' * 40)
        self.assertFalse(os.path.exists(os.path.join(self.cfg['private_dir'], 'staging', OP)))
        manifest = os.path.join(op['backup_dir'], 'manifest.json')
        self.assertEqual(os.stat(manifest).st_mode & 0o777, 0o600)
        with open(manifest) as handle:
            self.assertEqual(json.load(handle)['previous_image_id'], OLD_IMAGE)
        # argv hygiene
        test_argv = next(c[1] for c in runner.calls if c[0] == 'test')
        for flag in ('--network', 'none', '--cap-drop', 'ALL', 'DJANGO_SECRET_KEY=test-only'):
            self.assertIn(flag, test_argv)
        self.assertFalse(any('/music' in a or '.env' in a or 'versus_app_data' in a for a in test_argv))
        up = next(c[1] for c in runner.calls if c[0] == 'compose-up')
        self.assertIn('--no-build', up)
        self.assertEqual(up[up.index('--pull') + 1], 'never')
        with open(up[up.index('-f', up.index('-f') + 1) + 1]) as handle:
            self.assertEqual(json.load(handle), {'services': {'app': {'image': NEW_REF, 'restart': 'no'}}})
        self.assertTrue(self.outcome)
        self.assertTrue(op['committed'])
        self.assertEqual(self.env_text(), 'X=1\nVERSUS_APP_IMAGE=' + NEW_REF + '\n')
        self.assertEqual(os.stat(self.cfg['env_file']).st_mode & 0o777, 0o600)
        self.assertEqual((op['previous_env_image'], op['env_image'], op['env_image_id']),
                         (None, NEW_REF, NEW_IMAGE))
        self.assertEqual((op['candidate_image_ref'], op['candidate_image_id']), (NEW_REF, NEW_IMAGE))
        # Tag resolved after build, before compose up and before the env write.
        inspects = [i for i, n in enumerate(names) if n == 'image inspect']
        self.assertEqual(len(inspects), 3)
        self.assertLess(inspects[1], names.index('compose-up'))
        build = next(c[1] for c in runner.calls if c[0] == 'build')
        self.assertEqual(build[build.index('--tag') + 1], NEW_REF)
        # Never the full inspect document (Config.Env holds secrets), never logged.
        for call in runner.calls:
            if call[0] in ('container inspect', 'image inspect', 'volume inspect', 'compose-ps'):
                if call[0] != 'compose-ps':
                    self.assertIn('--format', call[1])
                self.assertFalse(call[3], call[0])
        # Helper containers have fixed op-scoped names and are force-removed.
        removed = [c[1][-1] for c in runner.calls if c[0] == 'rm --force']
        self.assertEqual(set(removed), {f'versus-update-test-{OP}', f'versus-update-backup-{OP}'})
        self.assertEqual(runner.helpers, set())
        git_envs = [c[2] for c in runner.calls if c[0].startswith('git-')]
        self.assertTrue(all(e['GIT_CONFIG_GLOBAL'] == os.devnull for e in git_envs))
        self.assertTrue(all('/' not in a or 'github.com' not in a or '@' not in a for c in runner.calls for a in c[1]))

    def test_tag_moved_before_launch_restores_old_app(self):
        runner, status, op = self.deploy(move_tag_after=1)
        self.assertEqual((status['phase'], status['error_code']), ('failed', 'start_failed'))
        self.assertNotIn('compose-up', self.names(runner))
        self.assertIn('start ' + OLD_ID, self.names(runner))
        self.assertNotIn('VERSUS_APP_IMAGE', self.env_text())

    def test_tag_moved_after_start_is_not_committed(self):
        runner, status, op = self.deploy(move_tag_after=2)
        self.assertFalse(self.outcome)
        self.assertEqual(status['phase'], 'recovery_required')
        self.assertNotIn('committed', op)
        self.assertNotIn('VERSUS_APP_IMAGE', self.env_text())

    def test_rerun_of_same_record_refused(self):
        self.deploy()
        with self.assertRaises(host.HostError):
            host.Deployment(self.cfg, OP, FakeRunner(self.cfg), clock, self.sleep, self.monotonic, UIDS)

    def assert_failed_safely(self, fail, code):
        runner, status, _ = self.deploy(fail=[fail])
        self.assertEqual((status['phase'], status['error_code']), ('failed', code))
        self.assertFalse(self.maintenance())
        self.assertNotIn('compose-up', self.names(runner))
        return runner

    def test_fetch_build_test_failures_keep_old_app(self):
        for fail, code in (('git-fetch', 'fetch_failed'), ('build', 'build_failed'), ('test', 'tests_failed')):
            with self.subTest(fail=fail):
                self.state.write_op(dict(REQUEST, created_at='2026-12-01T12:00:00Z', phase='accepted'))
                runner = self.assert_failed_safely(fail, code)
                self.assertNotIn('compose-stop', self.names(runner))

    def test_backup_failure_restarts_old(self):
        runner = self.assert_failed_safely('backup', 'backup_failed')
        self.assertIn('start ' + OLD_ID, self.names(runner))
        self.assertTrue(runner.running[OLD_ID])

    def test_backup_failure_and_restart_failure_requires_recovery(self):
        runner, status, _ = self.deploy(fail=['backup', 'start ' + OLD_ID])
        self.assertEqual(status['phase'], 'recovery_required')
        self.assertTrue(self.state.recovery_pending())

    def test_admission_busy(self):
        lock = self.state.admission_lock_path()
        child = subprocess.Popen([sys.executable, '-c', 'import fcntl,os,sys,time;'
                                  'fd=os.open(sys.argv[1],os.O_RDONLY);fcntl.flock(fd,fcntl.LOCK_SH);'
                                  'print("L",flush=True);time.sleep(30)', lock], stdout=subprocess.PIPE)
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        child.stdout.readline()
        runner, status, _ = self.deploy()
        self.assertEqual((status['phase'], status['error_code']), ('failed', 'app_busy'))
        self.assertFalse(self.maintenance())
        self.assertNotIn('compose-stop', self.names(runner))

    def test_start_failure_requires_recovery(self):
        runner, status, _ = self.deploy(fail=['compose-up'])
        self.assertEqual((status['phase'], status['error_code']), ('recovery_required', 'start_failed'))
        self.assertTrue(self.maintenance())
        self.assertTrue(self.state.recovery_pending())
        self.assertNotIn('start ' + OLD_ID, self.names(runner))

    def test_readiness_timeout_stops_candidate(self):
        runner, status, _ = self.deploy(ready_after=100)
        self.assertEqual((status['phase'], status['error_code']), ('recovery_required', 'readiness_timeout'))
        self.assertFalse(runner.running[NEW_ID])
        self.assertTrue(self.maintenance())

    def test_readiness_retry_then_ok(self):
        _, status, _ = self.deploy(ready_after=2)
        self.assertEqual(status['phase'], 'complete')

    def test_backup_retention_keeps_current(self):
        backups = host.ensure_private_dir(self.cfg['private_dir'], 'backups')
        for i in range(4):
            os.mkdir(os.path.join(backups, f'2026010{i}T000000Z-{OP2}'))
        _, status, op = self.deploy()
        self.assertEqual(status['phase'], 'complete')
        remaining = sorted(os.listdir(backups))
        self.assertEqual(len(remaining), 2)
        self.assertIn(os.path.basename(op['backup_dir']), remaining)

    # --- commit boundary: nothing after "complete" may fail or stop the app

    def assert_committed_healthy(self, runner, status, op):
        self.assertTrue(self.outcome)
        self.assertEqual(op['phase'], 'complete')
        self.assertTrue(op['committed'])
        self.assertTrue(runner.running[NEW_ID])
        self.assertFalse(self.state.recovery_pending())
        names = self.names(runner)
        self.assertNotIn('compose-stop', names[names.index('compose-up'):])
        self.assertIn('VERSUS_APP_IMAGE=' + NEW_REF, self.env_text())

    def test_prune_error_is_private_warning_only(self):
        def patch(deployment):
            def broken():
                raise OSError('disk')
            deployment.prune_backups = broken
        runner, status, op = self.deploy(patch=patch)
        self.assert_committed_healthy(runner, status, op)
        self.assertEqual(status['phase'], 'complete')
        self.assertNotIn('error_code', status)
        self.assertEqual(op['warnings'], ['prune_failed'])
        self.assertFalse(self.maintenance())

    def test_maintenance_release_failure_keeps_complete_and_needs_explicit_recovery(self):
        def patch(deployment):
            original = deployment.state.set_maintenance

            def set_maintenance(on):
                if not on:
                    raise OSError('readonly')
                original(on)
            deployment.state.set_maintenance = set_maintenance
        runner, status, op = self.deploy(patch=patch)
        self.assert_committed_healthy(runner, status, op)
        self.assertEqual(status['phase'], 'complete')
        self.assertTrue(op['maintenance_stuck'])
        self.assertTrue(self.maintenance())
        # New updates are refused until the operator recovers explicitly.
        lock_fd, _ = host.open_deploy_lock(self.cfg['private_dir'])
        os.close(lock_fd)
        out = io.StringIO()
        recovered = FakeRunner(self.cfg)
        recovered.up, recovered.running[NEW_ID] = True, True
        moved = FakeRunner(self.cfg, move_tag_after=0)  # tag no longer names the committed id
        moved.up, moved.running[NEW_ID] = True, True
        self.assertEqual(host.recover(self.cfg, moved, UIDS, io.StringIO(), clock), 1)
        self.assertTrue(self.maintenance())
        self.assertEqual(host.recover(self.cfg, recovered, UIDS, out, clock), 0)
        self.assertFalse(self.maintenance())
        self.assertNotIn('start ' + OLD_ID, self.names(recovered))
        self.assertEqual(protocol.read_status(self.cfg['state_dir'])['phase'], 'complete')

    def test_status_write_failure_after_commit_is_not_downgraded(self):
        def patch(deployment):
            original = deployment.state.write_status

            def write_status(op, phase, error_code=None):
                if phase == 'complete':
                    raise OSError('full')
                original(op, phase, error_code)
            deployment.state.write_status = write_status
        runner, status, op = self.deploy(patch=patch)
        self.assert_committed_healthy(runner, status, op)
        self.assertEqual(status['phase'], 'checking')  # public status lagging
        self.assertIn('status_write_failed', op['warnings'])
        # The next entry republishes the committed record, never "interrupted".
        host.recover_stale(self.state, True)
        self.assertEqual(protocol.read_status(self.cfg['state_dir'])['phase'], 'complete')
        self.assertEqual(self.state.read_op(OP)['phase'], 'complete')

    def test_env_write_failure_before_commit_requires_recovery(self):
        def patch(deployment):
            def broken(*args):
                raise OSError('readonly')
            host_write = host.write_env_image
            host.write_env_image = broken
            self.addCleanup(setattr, host, 'write_env_image', host_write)
        before = self.env_text()
        runner, status, op = self.deploy(patch=patch)
        self.assertFalse(self.outcome)
        self.assertEqual(status['phase'], 'recovery_required')
        self.assertNotIn('committed', op)
        self.assertEqual(self.env_text(), before)
        self.assertNotIn('start ' + OLD_ID, self.names(runner))

    def test_bad_env_file_fails_before_touching_app(self):
        for content in (b'VERSUS_APP_IMAGE=a\nVERSUS_APP_IMAGE=b\n', b'export X=1\n',
                        b'S="multi\nVERSUS_APP_IMAGE=evil"\n', b'VERSUS_APP_IMAGE = x\n'):
            with self.subTest(content=content):
                self.state.write_op(dict(REQUEST, created_at='2026-12-01T12:00:00Z', phase='accepted'))
                self.write('deploy/.env', content, 0o600)
                runner, status, _ = self.deploy()
                self.assertEqual((status['phase'], status['error_code']), ('failed', 'config_error'))
                self.assertEqual(runner.calls, [])
                with open(self.cfg['env_file'], 'rb') as handle:
                    self.assertEqual(handle.read(), content)

    # --- failure handling never silently succeeds

    def test_fail_handler_exception_falls_back_to_recovery(self):
        def patch(deployment):
            def broken(code):
                raise OSError('state dir gone')
            deployment.fail = broken
        with mock.patch('sys.stderr', new_callable=io.StringIO) as err:
            runner, status, op = self.deploy(patch=patch, fail=['backup'])
        self.assertIn('run --recover', err.getvalue())
        self.assertFalse(self.outcome)
        self.assertEqual((status['phase'], status['error_code']), ('recovery_required', 'backup_failed'))
        self.assertEqual(self.state.recovery_operation(), OP)
        self.assertEqual(op['phase'], 'recovery_required')

    # --- helper containers

    def test_test_timeout_force_removes_named_container(self):
        runner, status, _ = self.deploy(timeout=['test'])
        self.assertEqual((status['phase'], status['error_code']), ('failed', 'tests_failed'))
        names = self.names(runner)
        self.assertEqual(names[names.index('test') + 1], 'rm --force')
        self.assertEqual(runner.calls[names.index('test') + 1][1][-1], f'versus-update-test-{OP}')
        self.assertEqual(runner.helpers, set())

    def test_lingering_backup_container_blocks_candidate(self):
        runner, status, _ = self.deploy(linger=[f'versus-update-backup-{OP}'])
        self.assertEqual((status['phase'], status['error_code']), ('failed', 'backup_failed'))
        self.assertNotIn('compose-up', self.names(runner))
        self.assertTrue(runner.running[OLD_ID])

    def test_backup_stdout_must_be_strict_json(self):
        class Noisy(FakeRunner):
            def run(self, argv, env, timeout, **kwargs):
                result = super().run(argv, env, timeout, **kwargs)
                if self.calls[-1][0] == 'backup':
                    return host.Result(0, b'warning\n' + result.stdout)
                return result
        runner = Noisy(self.cfg)
        host.Deployment(self.cfg, OP, runner, clock, self.sleep, self.monotonic, UIDS).execute()
        status = protocol.read_status(self.cfg['state_dir'])
        self.assertEqual((status['phase'], status['error_code']), ('failed', 'backup_failed'))


class EnvFileTests(Env):
    def parse(self, data):
        return host.parse_env_file(data)

    def test_preserves_comments_order_and_other_secrets(self):
        content = b'# header\nDJANGO_SECRET_KEY="a#b c"\n\nVERSUS_APP_IMAGE=' + OLD_IMAGE.encode() + b'\r\nZ=1'
        self.write('deploy/.env', content, 0o600)
        host.write_env_image(self.cfg, UIDS, NEW_REF)
        with open(self.cfg['env_file'], 'rb') as handle:
            self.assertEqual(handle.read(), content.replace(OLD_IMAGE.encode(), NEW_REF.encode()))
        st = os.stat(self.cfg['env_file'])
        self.assertEqual((st.st_mode & 0o777, st.st_uid), (0o600, os.getuid()))
        self.assertEqual(self.parse(b'A=1\nB=2')[1], None)
        self.write('deploy/.env', b'A=1', 0o600)
        host.write_env_image(self.cfg, UIDS, NEW_REF)
        with open(self.cfg['env_file'], 'rb') as handle:
            self.assertEqual(handle.read(), b'A=1\nVERSUS_APP_IMAGE=' + NEW_REF.encode() + b'\n')

    def test_rejections_do_not_leak_contents(self):
        for data in (b'VERSUS_APP_IMAGE=a\nVERSUS_APP_IMAGE=a\n', b'export VERSUS_APP_IMAGE=x\n',
                     b' VERSUS_APP_IMAGE=x\n', b'VERSUS_APP_IMAGE =x\n', b'VERSUS_APP_IMAGE=$(id)\n',
                     b"K='top-secret\n", b'K="top-secret\\"\n', b'not an assignment top-secret\n',
                     b'K=\xff\n', b'K=\x00\n', b'K=a\rVERSUS_APP_IMAGE=x\n',
                     # only local helper/rollback tags or a legacy id: no registries
                     b'VERSUS_APP_IMAGE=versus-app\n', b'VERSUS_APP_IMAGE=ghcr.io/evil/app:1\n',
                     b'VERSUS_APP_IMAGE=versus-update:latest\n', b'VERSUS_APP_IMAGE=versus-update@' + NEW_IMAGE.encode() + b'\n',
                     b'VERSUS_APP_IMAGE=' + NEW_REF.encode() + b'x\n'):
            with self.subTest(data=data):
                with self.assertRaises(host.HostError) as ctx:
                    self.parse(data)
                self.assertEqual(ctx.exception.code, 'config_error')
                self.assertNotIn('top-secret', ctx.exception.detail)
        self.assertEqual(self.parse(b'K="one # two"\nVERSUS_APP_IMAGE=' + NEW_IMAGE.encode())[2], NEW_IMAGE)
        self.assertEqual(self.parse(b'VERSUS_APP_IMAGE=\n')[2], '')
        rollback = 'versus-update:rollback-' + 'f' * 32
        for value in (NEW_REF, rollback, OLD_IMAGE):
            self.assertEqual(self.parse(b'VERSUS_APP_IMAGE=' + value.encode() + b'\n')[2], value)
        self.assertEqual(self.parse(b'OTHER_VERSUS_APP_IMAGE=x\n')[1], None)

    def test_env_file_must_be_private_and_trusted(self):
        os.chmod(self.cfg['env_file'], 0o644)
        with self.assertRaises(host.HostError):
            host.validate_config(dict(self.raw), UIDS)
        os.chmod(self.cfg['env_file'], 0o600)
        with self.assertRaises(host.HostError):
            host.write_env_image(self.cfg, UIDS, 'versus-app')  # only helper tags
        for value in (NEW_IMAGE, 'versus-update:rollback-' + 'f' * 32):
            with self.assertRaises(host.HostError):
                host.write_env_image(self.cfg, UIDS, value)


class RecoveryTests(Env):
    def setUp(self):
        super().setUp()
        self.state = host.State(self.cfg, clock)
        self.state.admission_lock_path()

    def interrupted(self, phase, **fields):
        op = dict(REQUEST, created_at='2026-12-01T11:00:00Z', phase=phase, maintenance_set=True,
                  previous_container=OLD_ID, previous_image_id=OLD_IMAGE, **fields)
        self.state.write_op(op)
        self.state.write_status(op, phase)
        self.state.set_maintenance(True)
        self.state.write_target(OP, COMMIT)

    def recover(self, runner):
        out = io.StringIO()
        return host.recover(self.cfg, runner, UIDS, out, clock), out.getvalue()

    def test_pre_candidate_interrupt_restores_previous_and_is_idempotent(self):
        self.interrupted('backing_up', app_stopped=True)
        runner = FakeRunner(self.cfg)
        runner.running[OLD_ID] = False
        code, out = self.recover(runner)
        self.assertEqual(code, 0, out)
        self.assertTrue(runner.running[OLD_ID])
        self.assertIn('start ' + OLD_ID, [c[0] for c in runner.calls])
        self.assertFalse(self.state.recovery_pending())
        self.assertFalse(self.state.maintenance_on())
        self.assertIsNone(protocol.read_target(self.cfg['state_dir']))
        status = protocol.read_status(self.cfg['state_dir'])
        self.assertEqual((status['phase'], status['error_code']), ('failed', 'interrupted'))
        removed = {c[1][-1] for c in runner.calls if c[0] == 'rm --force'}
        self.assertEqual(removed, {f'versus-update-test-{OP}', f'versus-update-backup-{OP}'})
        again = FakeRunner(self.cfg)
        self.assertEqual(self.recover(again)[0], 0)
        self.assertNotIn('start ' + OLD_ID, [c[0] for c in again.calls])

    def test_wrong_image_is_not_restarted(self):
        self.interrupted('backing_up', app_stopped=True)
        self.state.write_op(dict(self.state.read_op(OP), previous_image_id=NEW_IMAGE))
        runner = FakeRunner(self.cfg)
        code, _ = self.recover(runner)
        self.assertEqual(code, 1)
        self.assertNotIn('start ' + OLD_ID, [c[0] for c in runner.calls])
        self.assertTrue(self.state.recovery_pending())
        self.assertTrue(self.state.maintenance_on())

    def test_after_candidate_start_never_boots_old(self):
        self.interrupted('checking', app_stopped=True, start_attempted=True,
                         backup_dir='/x/backups/b', candidate_image_id=NEW_IMAGE)
        runner = FakeRunner(self.cfg)
        runner.running[OLD_ID] = False
        code, out = self.recover(runner)
        self.assertEqual(code, 1)
        self.assertNotIn('start ' + OLD_ID, [c[0] for c in runner.calls])
        self.assertEqual(self.state.recovery_operation(), OP)
        self.assertTrue(self.state.maintenance_on())
        self.assertEqual(protocol.read_status(self.cfg['state_dir'])['phase'], 'recovery_required')
        self.assertIn('/x/backups/b', out)
        self.assertIn('NOT started automatically', out)
        self.assertEqual(self.recover(FakeRunner(self.cfg))[0], 1)  # stays explicit

    def test_busy_while_worker_holds_lock(self):
        self.interrupted('backing_up', app_stopped=True)
        fd, _ = host.open_deploy_lock(self.cfg['private_dir'])
        self.assertTrue(host.try_lock(fd))
        try:
            # flock is per open description: recover's own open must block.
            code, out = self.recover(FakeRunner(self.cfg))
        finally:
            os.close(fd)
        self.assertEqual(code, 1)
        self.assertIn('busy', out)
        self.assertEqual(protocol.read_status(self.cfg['state_dir'])['phase'], 'backing_up')

    def test_nothing_pending(self):
        self.assertEqual(self.recover(FakeRunner(self.cfg)), (0, 'no recovery required\n'))


class OperatorCommandTests(Env):
    def setUp(self):
        super().setUp()
        self.write('cfg.json', json.dumps(self.raw).encode(), 0o600)
        self.install = install_fixture(self)

    def check(self):
        return host.check(self.path('cfg.json'), UIDS, self.install)

    def test_check_is_read_only_and_initialize_is_idempotent(self):
        lock = os.path.join(self.cfg['state_dir'], protocol.ADMISSION_LOCK_FILE)
        self.assertEqual(self.check(), 1)
        self.assertFalse(os.path.exists(lock))
        self.assertEqual(os.listdir(self.cfg['private_dir']), [])
        out = io.StringIO()
        self.assertEqual(host.operator('--initialize', self.path('cfg.json'), UIDS, out=out), 0)
        self.assertEqual(host.operator('--initialize', self.path('cfg.json'), UIDS, out=out), 0)
        self.assertTrue(os.path.isfile(lock))
        self.assertEqual(self.check(), 0)
        os.chmod(self.path('cfg.json'), 0o644)
        self.assertEqual(self.check(), 1)

    def test_check_from_dev_checkout_fails(self):
        # Production paths: this checkout is not the installed helper.
        with mock.patch('sys.stderr', io.StringIO()) as err:
            self.assertEqual(host.check(self.path('cfg.json'), UIDS), 1)
        self.assertNotIn('config ok', err.getvalue())

    def test_initialize_refuses_interrupted_operation(self):
        state = host.State(self.cfg, clock)
        op = dict(REQUEST, created_at='2026-12-01T11:00:00Z', phase='replacing')
        state.write_op(op)
        state.write_status(op, 'replacing')
        out = io.StringIO()
        self.assertEqual(host.operator('--initialize', self.path('cfg.json'), UIDS, out=out), 1)
        self.assertFalse(os.path.exists(os.path.join(self.cfg['state_dir'], protocol.ADMISSION_LOCK_FILE)))

    def test_recover_does_not_need_ssh_original_command(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(host.operator('--recover', self.path('cfg.json'), UIDS, FakeRunner(self.cfg), out), 0)

    def test_maintenance_left_set_refuses_new_updates(self):
        host.State(self.cfg, clock).set_maintenance(True)
        self.assertEqual(host.accept(self.cfg, REQUEST, FakeGitHub(), lambda *a: None, clock),
                         (False, 'recovery_required'))


def install_fixture(env):
    """Fake installed layout: lib dir, wrapper, interpreter symlink -> real file."""
    lib = env.path('lib/deployment')
    os.makedirs(lib, 0o755)
    os.chmod(env.path('lib'), 0o755)
    for name in ('host.py', 'protocol.py', '__init__.py'):
        env.write(f'lib/deployment/{name}', b'# x\n')
    env.write('bin/python3.11', b'#!/bin/sh\n', 0o755)
    os.symlink('python3.11', env.path('bin/python3'))
    env.write('bin/versus-update', (f'#!/bin/sh\nexec {env.path("bin/python3")} -I -B '
                                    f'{lib}/host.py "$@"\n').encode(), 0o755)
    return {'script': f'{lib}/host.py', 'package_file': f'{lib}/__init__.py',
            'protocol_file': f'{lib}/protocol.py', 'wrapper': env.path('bin/versus-update'),
            'install_dir': lib, 'executable': env.path('bin/python3.11')}


class InstallationTests(Env):
    def setUp(self):
        super().setUp()
        self.install = install_fixture(self)

    def verify(self, **overrides):
        host.verify_installation(UIDS, **dict(self.install, **overrides))

    def rejects(self, **overrides):
        with self.assertRaises(host.HostError):
            self.verify(**overrides)

    def test_valid_and_interpreter_symlink_is_dereferenced(self):
        self.verify()
        self.verify(executable=self.path('bin/python3'))
        os.chmod(self.path('bin/python3.11'), 0o777)
        self.rejects()

    def test_module_paths_must_be_the_install_dir_without_symlinks(self):
        self.rejects(script=host.__file__)
        self.rejects(protocol_file=self.path('deploy/compose.yaml'))
        os.symlink(self.path('lib'), self.path('liblink'))
        self.rejects(install_dir=self.path('liblink/deployment'),
                     script=self.path('liblink/deployment/host.py'))
        os.unlink(self.install['protocol_file'])
        os.symlink(self.path('deploy/compose.yaml'), self.install['protocol_file'])
        self.rejects()

    def test_untrusted_files_and_pycache(self):
        os.chmod(self.install['script'], 0o666)
        self.rejects()
        os.chmod(self.install['script'], 0o644)
        os.mkdir(self.path('lib/deployment/__pycache__'))
        self.rejects()

    def test_wrapper_content_and_interpreter(self):
        good = open(self.install['wrapper'], 'rb').read()
        for data in (good + b'id\n', good.replace(b' -I -B', b''),
                     good.replace(b'host.py', b'other.py')):
            with self.subTest(data=data):
                self.write('bin/versus-update', data, 0o755)
                self.rejects()
        self.write('bin/versus-update', good, 0o644)
        self.rejects()
        self.write('bin/versus-update', good, 0o755)
        self.write('bin/other', b'#!/bin/sh\n', 0o755)
        self.rejects(executable=self.path('bin/other'))
        os.symlink('python3', self.path('bin/py'))  # two hops: py -> python3 -> python3.11
        self.rejects(executable=self.path('bin/py'))


class RunnerTests(Env):
    def test_runs_argv_with_timeout_and_bounded_redacted_log(self):
        log = os.path.join(self.cfg['private_dir'], 'x.log')
        runner = host.Runner(log)
        result = runner.run([sys.executable, '-c', 'print("hello SECRET")'], host.base_env('/'), 10,
                            redact=['SECRET'])
        self.assertTrue(result.ok)
        self.assertIn(b'SECRET', result.stdout)
        with open(log, 'rb') as handle:
            self.assertNotIn(b'SECRET', handle.read())
        slow = runner.run([sys.executable, '-c', 'import time; time.sleep(30)'], host.base_env('/'), 1)
        self.assertTrue(slow.timed_out)
        with self.assertRaises(host.HostError):
            runner.run('echo hi', {}, 1)

    def test_stdout_strict_and_separate_from_stderr(self):
        log = os.path.join(self.cfg['private_dir'], 'y.log')
        runner = host.Runner(log)
        code = ('import sys; sys.stderr.write("noise SECRET\\n"); sys.stderr.flush(); '
                'print(\'{"Config": {"Env": ["K=\' + "TOP" + "VALUE" + \'"]}}\')')
        result = runner.run([sys.executable, '-c', code], host.base_env('/'), 10, redact=['SECRET'], log=False)
        self.assertEqual(json.loads(result.stdout), {'Config': {'Env': ['K=TOPVALUE']}})
        self.assertEqual(host._json(result, 'x', 'internal_error'), {'Config': {'Env': ['K=TOPVALUE']}})
        with open(log, 'rb') as handle:
            logged = handle.read()
        self.assertIn(b'noise [redacted]', logged)
        self.assertNotIn(b'TOPVALUE', logged)
        self.assertNotIn(b'SECRET', logged)
        self.assertEqual(os.stat(log).st_mode & 0o777, 0o600)

    def test_truncated_stdout_is_never_parsed(self):
        runner = host.Runner(None)
        code = 'import sys; sys.stdout.write("[" + "1," * %d + "1]")' % host.MAX_CAPTURE_BYTES
        result = runner.run([sys.executable, '-c', code], host.base_env('/'), 10)
        self.assertTrue(result.truncated)
        with self.assertRaises(host.HostError):
            host._json(result, 'x', 'internal_error')

    def test_log_is_capped(self):
        log = os.path.join(self.cfg['private_dir'], 'z.log')
        runner = host.Runner(log)
        code = 'import sys; sys.stderr.write("x" * %d)' % (host.MAX_LOG_BYTES + 4096)
        runner.run([sys.executable, '-c', code], host.base_env('/'), 20)
        runner.note('after\n')
        self.assertLessEqual(os.path.getsize(log), host.MAX_LOG_BYTES + 64)

    def test_failing_heartbeat_kills_child(self):
        runner = host.Runner(None)
        marker = os.path.join(self.root, 'alive')
        code = 'import time,sys; time.sleep(3); open(sys.argv[1], "w").close()'

        def tick():
            raise OSError('status write failed')
        with mock.patch.object(host, 'HEARTBEAT_SECONDS', 0.1):
            with self.assertRaises(OSError):
                runner.run([sys.executable, '-c', code, marker], host.base_env('/'), 10, tick=tick)
        time.sleep(3.5)
        self.assertFalse(os.path.exists(marker))

    def test_log_retention(self):
        logs = host.ensure_private_dir(self.cfg['private_dir'], 'logs')
        for i in range(host.LOG_RETENTION + 5):
            path = os.path.join(logs, f'00000000-0000-4000-8000-{i:012d}.log')
            with open(path, 'w'):
                pass
            os.utime(path, (i, i))
        with open(os.path.join(logs, 'recover.log'), 'w'):
            pass
        host.prune_logs(self.cfg['private_dir'], OP)
        names = os.listdir(logs)
        self.assertIn('recover.log', names)
        self.assertEqual(len([n for n in names if n != 'recover.log']), host.LOG_RETENTION - 1)
        self.assertNotIn('00000000-0000-4000-8000-000000000000.log', names)

    def test_no_shell_true_in_source(self):
        with open(host.__file__) as handle:
            source = handle.read()
        self.assertNotIn('shell=True', source)
        self.assertNotIn('os.system', source)


class MainTests(unittest.TestCase):
    def test_unknown_args_rejected(self):
        self.assertEqual(host.main(['--anything']), 2)
        self.assertEqual(host.main(['--check', 'extra']), 2)
        self.assertEqual(host.main(['--recover', 'x']), 2)
        self.assertEqual(host.main(['--initialize', '--recover']), 2)
        self.assertEqual(host.worker(['bad', '1', '2']), 2)


if __name__ == '__main__':
    unittest.main()
