"""
Root-owned NAS host helper for admin-triggered updates (standard library only).

Installed outside any release checkout (for example
``/usr/local/lib/versus-update/deployment/host.py``) together with
``deployment/protocol.py`` and run as root through a fixed sudo rule from an
SSH forced command. It never trusts the caller: the request is re-validated,
the release is resolved against the fixed GitHub repository, and every path
and command comes from the root-owned trusted configuration.

Invocation modes (no other arguments are accepted):

* no arguments: forced-command entry. Requires ``SSH_ORIGINAL_COMMAND`` to be
  exactly ``versus-update``; reads one JSON request (<= 1024 bytes) from stdin
  with a bounded timeout and prints one acknowledgement line.
* ``--worker <operation_id> <lock_fd> <ready_fd>``: internal, only meaningful
  when spawned by the entry process, which passes the already-locked
  deployment lock descriptor. The worker verifies it really holds that lock.
* ``--check``: validate the installed helper files, wrapper and interpreter
  (see ``verify_installation``), the trusted configuration, env file and an
  existing ``admission.lock``; exit 0/1. Read-only: it never changes state.
* ``--initialize``: root bootstrap. Validates the configuration, refuses while
  a worker holds the deployment lock or a non-terminal status exists, then
  creates the private directories and ``admission.lock``. Idempotent.
* ``--recover``: root operator command (never reachable through the forced
  command, which accepts no arguments). Takes the deployment lock, marks a
  stale interrupted job, and only restores the *previous* container when no
  candidate start was ever attempted and the container still runs the
  recorded image. After a candidate start it never boots the old image; it
  prints the backup location and leaves ``recovery_required`` in place.

Images: each operation builds a unique local tag
``versus-update:<commit>-<operation id without dashes>`` and records the
immutable image id separately. Tags are mutable, so the helper re-verifies that
the tag still resolves to the recorded id before the Compose launch, checks the
running container's image id exactly, and after the candidate is healthy
atomically sets ``VERSUS_APP_IMAGE=<that tag>`` in the trusted env file (only
that exact key; every other line is preserved), so a later operator
``docker compose up -d --no-build`` keeps the deployed image. The operator must
never ``docker compose build`` once a managed deployment has happened.

No subprocess uses a shell or an interpolated command string.
"""

import base64
import errno
import fcntl
import json
import os
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

# abspath, not realpath: a symlinked install is rejected by --check, never followed.
_PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PACKAGE_ROOT not in sys.path:
    sys.path.insert(0, _PACKAGE_ROOT)

from deployment import protocol  # noqa: E402

CONFIG_PATH = '/etc/versus-update.json'
INSTALL_DIR = '/usr/local/lib/versus-update/deployment'
WRAPPER_PATH = '/usr/local/sbin/versus-update'
REPO_URL = f'https://github.com/{protocol.REPOSITORY}.git'
API_ROOT = f'https://api.github.com/repos/{protocol.REPOSITORY}'
SAFE_PATH = '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'
IMAGE_REPOSITORY = 'versus-update'
NULL_OPERATION = '00000000-0000-0000-0000-000000000000'

STDIN_TIMEOUT = 5.0
READY_TIMEOUT = 10.0
HEARTBEAT_SECONDS = 10.0
GITHUB_TIMEOUT = 10.0
MAX_API_BYTES = 1024 * 1024
MAX_CAPTURE_BYTES = 256 * 1024
MAX_LOG_BYTES = 2 * 1024 * 1024
MAX_READINESS_BYTES = 4096
MAX_ENV_BYTES = 64 * 1024
LOG_RETENTION = 20
ENV_IMAGE_KEY = 'VERSUS_APP_IMAGE'
OPERATION_LABEL = 'versus.update.operation'
RECOVERY_MARKER = 'RECOVERY_REQUIRED'

# Public error codes; anything else is reported as internal_error.
ERROR_CODES = frozenset({
    'invalid_request', 'invalid_command', 'config_error', 'not_root', 'busy',
    'operation_conflict', 'recovery_required', 'release_not_found', 'release_invalid',
    'release_mismatch', 'github_unavailable', 'launch_failed', 'fetch_failed',
    'build_failed', 'tests_failed', 'app_inspect_failed', 'app_busy', 'stop_failed',
    'backup_failed', 'start_failed', 'readiness_failed', 'readiness_timeout',
    'interrupted', 'internal_error',
})
# Phases where the running app was never touched: an interrupted job is just failed.
SAFE_PHASES = frozenset({'accepted', 'preparing', 'building', 'testing'})

NAME_RE = re.compile(r'\A[a-z0-9][a-z0-9_-]{0,62}\Z')
VOLUME_RE = re.compile(r'\A[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z')
FILE_RE = re.compile(r'\A[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z')
DOTFILE_RE = re.compile(r'\A\.?[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z')
PATH_RE = re.compile(r'\A/[A-Za-z0-9/._-]{0,4095}\Z')
CONTAINER_PATH_RE = re.compile(r'\A/[A-Za-z0-9/_-]{0,255}\Z')
TEST_LABEL_RE = re.compile(r'\A[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*\Z')
CONTAINER_ID_RE = re.compile(r'\A[0-9a-f]{64}\Z')
IMAGE_ID_RE = re.compile(r'\Asha256:[0-9a-f]{64}\Z')
# Per-operation tag written by the helper; ``rollback-`` tags are created by
# the operator during a manual rollback (README, Recovery).
DEPLOY_REF_RE = re.compile(r'\Aversus-update:[0-9a-f]{40}-[0-9a-f]{32}\Z')
LOCAL_REF_RE = re.compile(r'\Aversus-update:([0-9a-f]{40}-[0-9a-f]{32}|rollback-[0-9a-f]{32})\Z')

DEFAULT_TEST_LABELS = ('library', 'versus_site.tests', 'versus_site.test_update')

CONFIG_SCHEMA = {
    # key: (type, required, default)
    'repository': (str, True, None),
    'docker': (str, True, None),
    'git': (str, True, None),
    'compose_file': (str, True, None),
    'env_file': (str, True, None),
    'project_dir': (str, True, None),
    'project_name': (str, True, None),
    'app_service': (str, True, None),
    'app_volume': (str, True, None),
    'volume_mount': (str, False, '/app/db'),
    'db_filename': (str, False, 'db.sqlite3'),
    'state_dir': (str, True, None),
    'private_dir': (str, True, None),
    'github_token_file': (str, False, None),
    'backup_retention': (int, False, 5),
    'restart_policy': (str, False, 'unless-stopped'),
    'test_labels': (list, False, list(DEFAULT_TEST_LABELS)),
    'admission_timeout_seconds': (int, False, 30),
    'stop_timeout_seconds': (int, False, 60),
    'fetch_timeout_seconds': (int, False, 300),
    'build_timeout_seconds': (int, False, 1800),
    'test_timeout_seconds': (int, False, 900),
    'backup_timeout_seconds': (int, False, 600),
    'command_timeout_seconds': (int, False, 120),
    'start_timeout_seconds': (int, False, 600),
    'readiness_interval_seconds': (int, False, 5),
}
TIMEOUT_LIMITS = (1, 7200)


class HostError(Exception):
    """A failure with a public error code; ``detail`` stays private."""

    def __init__(self, code, detail=''):
        super().__init__(detail or code)
        self.code = code if code in ERROR_CODES else 'internal_error'
        self.detail = detail


# --------------------------------------------------------------------------
# Trusted filesystem checks


def _check_component(path, st, trusted_uids, private=False):
    if stat.S_ISLNK(st.st_mode):
        raise HostError('config_error', f'symlink in trusted path: {path}')
    if st.st_uid not in trusted_uids:
        raise HostError('config_error', f'untrusted owner: {path}')
    if st.st_mode & 0o022:
        raise HostError('config_error', f'group/other writable: {path}')
    if private and st.st_mode & 0o077:
        raise HostError('config_error', f'not private: {path}')


def verify_trusted_path(path, trusted_uids, kind='file', private=False):
    """
    Require an absolute normalized path whose every component (from ``/``) is
    a non-symlink owned by a trusted uid and not group/other writable.
    """
    if not isinstance(path, str) or not PATH_RE.match(path) or os.path.normpath(path) != path:
        raise HostError('config_error', f'path not absolute/normalized: {path!r}')
    if '..' in path.split('/'):
        raise HostError('config_error', 'dot-dot in path')
    current = '/'
    _check_component(current, os.lstat(current), trusted_uids)
    parts = [p for p in path.split('/') if p]
    for index, part in enumerate(parts):
        current = os.path.join(current, part)
        try:
            st = os.lstat(current)
        except FileNotFoundError as exc:
            raise HostError('config_error', f'missing: {current}') from exc
        last = index == len(parts) - 1
        _check_component(current, st, trusted_uids, private=private and last)
        if not last and not stat.S_ISDIR(st.st_mode):
            raise HostError('config_error', f'not a directory: {current}')
    if kind == 'file' and not stat.S_ISREG(st.st_mode):
        raise HostError('config_error', f'not a regular file: {path}')
    if kind == 'dir' and not stat.S_ISDIR(st.st_mode):
        raise HostError('config_error', f'not a directory: {path}')
    return path


def read_trusted_file(path, trusted_uids, limit, private=False):
    verify_trusted_path(path, trusted_uids, 'file', private=private)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0))
    try:
        st = os.fstat(fd)
        _check_component(path, st, trusted_uids, private=private)
        if not stat.S_ISREG(st.st_mode):
            raise HostError('config_error', 'not a regular file')
        data = b''
        while len(data) <= limit:
            chunk = os.read(fd, limit + 1 - len(data))
            if not chunk:
                break
            data += chunk
    finally:
        os.close(fd)
    if len(data) > limit:
        raise HostError('config_error', f'file too large: {path}')
    return data


def _fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(directory, name, data, mode, owner=None):
    """Durably replace ``directory/name`` (never following a symlink)."""
    if not DOTFILE_RE.match(name):
        raise HostError('internal_error', 'bad state file name')
    fd, tmp = tempfile.mkstemp(prefix='.' + name + '.', dir=directory)
    try:
        if owner is not None:
            os.fchown(fd, owner[0], owner[1])
        os.fchmod(fd, mode)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
        os.close(fd)
        fd = None
        os.replace(tmp, os.path.join(directory, name))
        tmp = None
    finally:
        if fd is not None:
            os.close(fd)
        if tmp is not None:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
    _fsync_dir(directory)


def remove_file(directory, name):
    try:
        os.unlink(os.path.join(directory, name))
    except FileNotFoundError:
        return
    _fsync_dir(directory)


def ensure_private_dir(parent, name):
    path = os.path.join(parent, name)
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
        raise HostError('config_error', f'unsafe private directory: {path}')
    os.chmod(path, 0o700)
    return path


# --------------------------------------------------------------------------
# Configuration


def _timeout(value, key):
    if not TIMEOUT_LIMITS[0] <= value <= TIMEOUT_LIMITS[1]:
        raise HostError('config_error', f'{key} out of range')


def validate_config(obj, trusted_uids):
    if not isinstance(obj, dict):
        raise HostError('config_error', 'config must be an object')
    unknown = set(obj) - set(CONFIG_SCHEMA)
    if unknown:
        raise HostError('config_error', f'unknown keys: {sorted(unknown)}')
    cfg = {}
    for key, (kind, required, default) in CONFIG_SCHEMA.items():
        if key not in obj or obj[key] is None:
            if required:
                raise HostError('config_error', f'missing {key}')
            cfg[key] = default
            continue
        value = obj[key]
        if type(value) is not kind:
            raise HostError('config_error', f'{key} must be {kind.__name__}')
        cfg[key] = value
    if cfg['repository'] != protocol.REPOSITORY:
        raise HostError('config_error', 'repository is fixed')
    for key in ('project_name', 'app_service'):
        if not NAME_RE.match(cfg[key]):
            raise HostError('config_error', f'invalid {key}')
    if not VOLUME_RE.match(cfg['app_volume']):
        raise HostError('config_error', 'invalid app_volume')
    if not FILE_RE.match(cfg['db_filename']):
        raise HostError('config_error', 'invalid db_filename')
    if not CONTAINER_PATH_RE.match(cfg['volume_mount']) or os.path.normpath(cfg['volume_mount']) != cfg['volume_mount'] or cfg['volume_mount'] == '/':
        raise HostError('config_error', 'invalid volume_mount')
    if cfg['restart_policy'] not in ('unless-stopped', 'always', 'on-failure'):
        raise HostError('config_error', 'invalid restart_policy')
    if not 1 <= cfg['backup_retention'] <= 100:
        raise HostError('config_error', 'backup_retention out of range')
    labels = cfg['test_labels']
    if not labels or len(labels) > 20 or not all(isinstance(x, str) and TEST_LABEL_RE.match(x) for x in labels):
        raise HostError('config_error', 'invalid test_labels')
    for key in CONFIG_SCHEMA:
        if key.endswith('_seconds'):
            _timeout(cfg[key], key)
    for key in ('docker', 'git', 'compose_file'):
        verify_trusted_path(cfg[key], trusted_uids, 'file')
    # The env file holds application secrets and the managed image key.
    verify_trusted_path(cfg['env_file'], trusted_uids, 'file', private=True)
    if os.path.dirname(cfg['env_file']) != cfg['project_dir'] or \
            not DOTFILE_RE.match(os.path.basename(cfg['env_file'])):
        raise HostError('config_error', 'env_file must be inside project_dir')
    if not os.access(cfg['docker'], os.X_OK) or not os.access(cfg['git'], os.X_OK):
        raise HostError('config_error', 'docker/git not executable')
    verify_trusted_path(cfg['project_dir'], trusted_uids, 'dir')
    verify_trusted_path(cfg['state_dir'], trusted_uids, 'dir')
    verify_trusted_path(cfg['private_dir'], trusted_uids, 'dir', private=True)
    if cfg['github_token_file'] is not None:
        verify_trusted_path(cfg['github_token_file'], trusted_uids, 'file', private=True)
    state, private = cfg['state_dir'], cfg['private_dir']
    if state == private or private.startswith(state + '/') or state.startswith(private + '/'):
        raise HostError('config_error', 'state_dir and private_dir must be separate')
    return cfg


def load_config(path=CONFIG_PATH, trusted_uids=frozenset({0})):
    data = read_trusted_file(path, trusted_uids, 64 * 1024, private=True)
    try:
        obj = json.loads(data.decode('utf-8'), parse_constant=protocol._reject_constant)
    except (UnicodeDecodeError, ValueError) as exc:
        raise HostError('config_error', 'invalid JSON config') from exc
    return validate_config(obj, trusted_uids)


def read_token(cfg, trusted_uids):
    if cfg['github_token_file'] is None:
        return None
    raw = read_trusted_file(cfg['github_token_file'], trusted_uids, 1024, private=True)
    token = raw.decode('ascii', 'strict').strip() if raw.isascii() else ''
    if not re.fullmatch(r'[A-Za-z0-9_]{20,255}', token):
        raise HostError('config_error', 'malformed token file')
    return token


# --------------------------------------------------------------------------
# Trusted env file: only the exact VERSUS_APP_IMAGE line is ever rewritten.
# The file holds secrets; its contents are never logged or echoed.

ENV_NAME_RE = re.compile(r'\A[ \t]*(export[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)[ \t]*=')
# Empty (manual builds), a helper/rollback local tag, or a legacy image id
# written by earlier helper versions. Registry references are rejected.


def env_image_value_ok(value):
    return value == '' or bool(LOCAL_REF_RE.match(value) or IMAGE_ID_RE.match(value))


def _quoted_unterminated(value):
    value = value.lstrip(' \t')
    if not value or value[0] not in '"\'':
        return False
    quote, rest, index = value[0], value[1:], 0
    while index < len(rest):
        if quote == '"' and rest[index] == '\\':
            index += 2
            continue
        if rest[index] == quote:
            return False
        index += 1
    return True


def parse_env_file(data):
    """
    Return ``(lines, index, value)`` where ``index`` is the line holding
    ``VERSUS_APP_IMAGE=`` (None if absent). Rejects anything that would make
    a single-line rewrite ambiguous: NUL/invalid UTF-8, ``export``, non
    assignment lines, multiline quoted values, and duplicate or non-canonical
    occurrences of the managed key. Errors never include file contents.
    """
    if b'\x00' in data:
        raise HostError('config_error', 'env_file contains NUL')
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        raise HostError('config_error', 'env_file is not UTF-8') from None
    # Compose splits on \n only (\r\n tolerated): never use str.splitlines.
    lines = re.split(r'(?<=\n)', text)
    if lines and lines[-1] == '':
        lines.pop()
    index, value = None, None
    for number, line in enumerate(lines, 1):
        body = line[:-1] if line.endswith('\n') else line
        if body.endswith('\r'):
            body = body[:-1]
        if '\r' in body:
            raise HostError('config_error', f'env_file line {number}: unsupported line break')
        stripped = body.strip()
        if not stripped or stripped.startswith('#'):
            continue
        match = ENV_NAME_RE.match(body)
        if not match:
            raise HostError('config_error', f'env_file line {number}: not KEY=VALUE')
        if match.group(1):
            raise HostError('config_error', f'env_file line {number}: export is not supported')
        if _quoted_unterminated(body[match.end():]):
            raise HostError('config_error', f'env_file line {number}: multiline values are not supported')
        if match.group(2) != ENV_IMAGE_KEY:
            continue
        if index is not None:
            raise HostError('config_error', f'env_file: duplicate {ENV_IMAGE_KEY}')
        if not body.startswith(ENV_IMAGE_KEY + '='):
            raise HostError('config_error', f'env_file line {number}: write {ENV_IMAGE_KEY}= without spaces')
        current = body[len(ENV_IMAGE_KEY) + 1:]
        if not env_image_value_ok(current):
            raise HostError('config_error', f'env_file: unsupported {ENV_IMAGE_KEY} value')
        index, value = number - 1, current
    return lines, index, value


def read_env_file(cfg, trusted_uids):
    """Validate the trusted, private (0600) env file; return its parse."""
    data = read_trusted_file(cfg['env_file'], trusted_uids, MAX_ENV_BYTES, private=True)
    return parse_env_file(data)


def write_env_image(cfg, trusted_uids, image_ref):
    """
    Atomically set ``VERSUS_APP_IMAGE=<image_ref>`` (only a per-operation
    helper tag), preserving every other byte, owner, group and mode 0600;
    then re-read and verify.
    """
    if not isinstance(image_ref, str) or not DEPLOY_REF_RE.match(image_ref):
        raise HostError('internal_error', 'refusing non-helper image reference')
    path = cfg['env_file']
    lines, index, _ = read_env_file(cfg, trusted_uids)
    st = os.lstat(path)
    new = f'{ENV_IMAGE_KEY}={image_ref}'
    if index is None:
        if lines and not lines[-1].endswith('\n'):
            lines[-1] += '\n'
        lines.append(new + '\n')
    else:
        old = lines[index]
        ending = old[len(old.rstrip('\r\n')):]
        lines[index] = new + ending
    atomic_write(os.path.dirname(path), os.path.basename(path), ''.join(lines).encode('utf-8'),
                 0o600, owner=(st.st_uid, st.st_gid))
    if read_env_file(cfg, trusted_uids)[2] != image_ref:
        raise HostError('internal_error', 'env image verification failed')


# --------------------------------------------------------------------------
# Subprocess execution (argument arrays only)


class Result:
    def __init__(self, returncode, stdout=b'', timed_out=False, truncated=False):
        self.returncode = returncode
        self.stdout = stdout
        self.timed_out = timed_out
        # stdout exceeded MAX_CAPTURE_BYTES: never parse a partial document.
        self.truncated = truncated

    @property
    def ok(self):
        return self.returncode == 0 and not self.timed_out


class Runner:
    """
    Run fixed argv lists with a sanitized env. stdout is captured (bounded)
    for strict parsing and stays separate from stderr; stderr only goes to the
    private, size-capped log. ``log=False`` keeps stdout out of the log (for
    inspect output); redaction applies to everything that is logged.
    """

    def __init__(self, log_path=None):
        self.log_path = log_path
        self.log_budget = MAX_LOG_BYTES
        self.log_lock = threading.Lock()

    def _log(self, data):
        with self.log_lock:
            if not self.log_path or self.log_budget <= 0 or not data:
                return
            data = data[:self.log_budget]
            self.log_budget -= len(data)
            if self.log_budget <= 0:
                data += b'\n[log truncated]\n'
            try:
                fd = os.open(self.log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            except OSError:
                return  # logging is best effort and must never break a phase
            try:
                os.write(fd, data)
            except OSError:
                pass
            finally:
                os.close(fd)

    def note(self, text):
        self._log(text.encode('utf-8', 'replace'))

    def run(self, argv, env, timeout, cwd=None, tick=None, redact=(), log=True):
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            raise HostError('internal_error', 'argv must be a list of strings')
        secrets = [s.encode() for s in redact if s]

        def scrub(data):
            for secret in secrets:
                data = data.replace(secret, b'[redacted]')
            return data

        self._log(scrub(f'\n$ {" ".join(argv)}\n'.encode('utf-8', 'replace')))
        proc = subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, cwd=cwd, close_fds=True, start_new_session=True,
        )
        captured = bytearray()
        overflow = [False]

        def read_stdout():
            for chunk in iter(lambda: proc.stdout.read(8192), b''):
                room = MAX_CAPTURE_BYTES - len(captured)
                if len(chunk) > room:
                    overflow[0] = True
                captured.extend(chunk[:max(room, 0)])
                if log:
                    self._log(scrub(chunk))

        def read_stderr():
            for chunk in iter(lambda: proc.stderr.read(8192), b''):
                self._log(scrub(chunk))

        threads = [threading.Thread(target=read_stdout, daemon=True),
                   threading.Thread(target=read_stderr, daemon=True)]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + timeout
        last_tick = time.monotonic()
        timed_out = False
        try:
            while proc.poll() is None:
                now = time.monotonic()
                if now >= deadline:
                    timed_out = True
                    _kill_group(proc)
                    break
                if tick and now - last_tick >= HEARTBEAT_SECONDS:
                    last_tick = now
                    tick()
                time.sleep(0.5)
        except BaseException:
            # A failing heartbeat must not leave the child running unobserved.
            _kill_group(proc)
            raise
        finally:
            for thread in threads:
                thread.join(5)
            proc.stdout.close()
            proc.stderr.close()
        self._log(f'[exit {proc.returncode}{" timeout" if timed_out else ""}]\n'.encode())
        return Result(proc.returncode, bytes(captured), timed_out, overflow[0])


def _kill_group(proc):
    for sig, wait in ((signal.SIGTERM, 10), (signal.SIGKILL, 5)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            proc.wait(wait)
            return
        except subprocess.TimeoutExpired:
            continue


def base_env(home):
    return {'PATH': SAFE_PATH, 'HOME': home, 'LANG': 'C', 'LC_ALL': 'C'}


def git_env(home, token):
    """Isolated git: no system/global config, hooks, prompts, helpers or submodules."""
    env = base_env(home)
    env.update({
        'GIT_CONFIG_NOSYSTEM': '1',
        'GIT_CONFIG_GLOBAL': os.devnull,
        'GIT_TERMINAL_PROMPT': '0',
        'GIT_ALLOW_PROTOCOL': 'https',
        'GIT_LFS_SKIP_SMUDGE': '1',
        'GIT_NO_REPLACE_OBJECTS': '1',
    })
    settings = [
        ('core.hooksPath', os.devnull),
        ('core.fsmonitor', 'false'),
        ('credential.helper', ''),
        ('submodule.recurse', 'false'),
        ('fetch.recurseSubmodules', 'false'),
        ('protocol.file.allow', 'never'),
        ('http.followRedirects', 'false'),
    ]
    if token:
        basic = base64.b64encode(f'x-access-token:{token}'.encode()).decode()
        settings.append(('http.https://github.com/.extraheader', f'Authorization: Basic {basic}'))
    env['GIT_CONFIG_COUNT'] = str(len(settings))
    for index, (key, value) in enumerate(settings):
        env[f'GIT_CONFIG_KEY_{index}'] = key
        env[f'GIT_CONFIG_VALUE_{index}'] = value
    return env


# --------------------------------------------------------------------------
# GitHub release validation


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class GitHub:
    def __init__(self, token=None):
        self.token = token
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def get(self, path):
        request = urllib.request.Request(API_ROOT + path, headers={
            'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': '2022-11-28',
            'User-Agent': 'versus-update-host',
        })
        if self.token:
            request.add_unredirected_header('Authorization', f'Bearer {self.token}')
        try:
            with self.opener.open(request, timeout=GITHUB_TIMEOUT) as response:
                data = response.read(MAX_API_BYTES + 1)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise HostError('release_not_found', f'GitHub 404 {path}') from None
            raise HostError('github_unavailable', f'GitHub HTTP {exc.code}') from None
        except (urllib.error.URLError, OSError) as exc:
            raise HostError('github_unavailable', type(exc).__name__) from None
        if len(data) > MAX_API_BYTES:
            raise HostError('github_unavailable', 'response too large')
        try:
            obj = json.loads(data.decode('utf-8'))
        except (UnicodeDecodeError, ValueError):
            raise HostError('github_unavailable', 'invalid JSON') from None
        if not isinstance(obj, dict):
            raise HostError('github_unavailable', 'unexpected JSON')
        return obj


def resolve_release(github, request):
    """Independently confirm release id -> tag -> commit on the fixed repository."""
    release = github.get(f'/releases/{request["release_id"]}')
    if release.get('id') != request['release_id'] or release.get('draft') is not False \
            or release.get('prerelease') is not False:
        raise HostError('release_invalid', 'draft/prerelease/id mismatch')
    tag = release.get('tag_name')
    if not protocol.is_tag(tag):
        raise HostError('release_invalid', 'unsupported tag format')
    if tag != request['tag']:
        raise HostError('release_mismatch', 'tag changed')
    obj = github.get(f'/git/ref/tags/{tag}').get('object')
    for _ in range(4):
        if not isinstance(obj, dict) or not protocol.is_commit(obj.get('sha')):
            raise HostError('release_invalid', 'bad ref object')
        if obj.get('type') == 'commit':
            break
        if obj.get('type') != 'tag':
            raise HostError('release_invalid', 'tag does not point at a commit')
        obj = github.get(f'/git/tags/{obj["sha"]}').get('object')
    else:
        raise HostError('release_invalid', 'tag chain too deep')
    if obj.get('type') != 'commit' or obj['sha'] != request['commit']:
        raise HostError('release_mismatch', 'commit changed')
    return obj['sha']


# --------------------------------------------------------------------------
# State and operation records


def now_utc():
    return datetime.now(timezone.utc).replace(microsecond=0)


class State:
    def __init__(self, cfg, clock=now_utc):
        self.cfg = cfg
        self.clock = clock
        self.state_dir = cfg['state_dir']
        self.private_dir = cfg['private_dir']
        self.ops_dir = ensure_private_dir(self.private_dir, 'operations')

    # public
    def write_status(self, op, phase, error_code=None):
        started = protocol.parse_timestamp(op['created_at'])
        now = max(self.clock(), started)
        data = protocol.build_status(op['operation_id'], phase, started, now, error_code)
        atomic_write(self.state_dir, protocol.STATUS_FILE, data, 0o644)

    def read_status(self):
        try:
            return protocol.read_status(self.state_dir)
        except protocol.ProtocolError:
            return None

    def set_maintenance(self, on):
        if on:
            atomic_write(self.state_dir, protocol.MAINTENANCE_FILE, b'1\n', 0o644)
        else:
            remove_file(self.state_dir, protocol.MAINTENANCE_FILE)

    def write_target(self, operation_id, commit):
        atomic_write(self.state_dir, protocol.TARGET_FILE, protocol.build_target(operation_id, commit), 0o644)

    def maintenance_on(self):
        return os.path.lexists(os.path.join(self.state_dir, protocol.MAINTENANCE_FILE))

    def admission_lock_path(self, create=True):
        return admission_lock(self.state_dir, create)

    # private
    def op_name(self, operation_id):
        if not protocol.is_operation_id(operation_id):
            raise HostError('invalid_request', 'bad operation id')
        return operation_id + '.json'

    def read_op(self, operation_id):
        path = os.path.join(self.ops_dir, self.op_name(operation_id))
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, 'rb') as handle:
            return json.loads(handle.read(64 * 1024).decode('utf-8'))

    def write_op(self, op):
        atomic_write(self.ops_dir, self.op_name(op['operation_id']),
                     json.dumps(op, sort_keys=True, indent=1).encode(), 0o600)

    def recovery_marker(self):
        return os.path.join(self.private_dir, RECOVERY_MARKER)

    def mark_recovery(self, operation_id):
        atomic_write(self.private_dir, RECOVERY_MARKER, (operation_id + '\n').encode(), 0o600)

    def recovery_pending(self):
        return os.path.lexists(self.recovery_marker())

    def recovery_operation(self):
        """Operation id named by the marker, '' if unreadable, None if absent."""
        try:
            fd = os.open(self.recovery_marker(), os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        except OSError:
            return ''
        with os.fdopen(fd, 'rb') as handle:
            value = handle.read(128).decode('ascii', 'replace').strip()
        return value if protocol.is_operation_id(value) else ''

    def clear_recovery(self):
        remove_file(self.private_dir, RECOVERY_MARKER)


def admission_lock(state_dir, create=True):
    """Return the safe admission.lock path; create it only when asked."""
    path = os.path.join(state_dir, protocol.ADMISSION_LOCK_FILE)
    if create:
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
            os.close(fd)
            _fsync_dir(state_dir)
        except FileExistsError:
            pass
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise HostError('config_error', 'admission.lock missing: run --initialize') from None
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o022:
        raise HostError('config_error', 'unsafe admission.lock')
    if create:
        os.chmod(path, 0o644)
    return path


def open_deploy_lock(private_dir):
    path = os.path.join(private_dir, 'deploy.lock')
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0), 0o600)
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
        os.close(fd)
        raise HostError('config_error', 'unsafe deploy.lock')
    return fd, path


def try_lock(fd, kind=fcntl.LOCK_EX):
    try:
        fcntl.flock(fd, kind | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
            return False
        raise


def holds_lock(fd, path):
    """True if ``fd`` is the lock file and its open description holds LOCK_EX."""
    try:
        a, b = os.fstat(fd), os.stat(path, follow_symlinks=False)
    except OSError:
        return False
    if (a.st_dev, a.st_ino) != (b.st_dev, b.st_ino):
        return False
    # Re-locking our own description succeeds; a foreign holder would block.
    probe = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        return not try_lock(probe)
    finally:
        os.close(probe)


# --------------------------------------------------------------------------
# Entry (forced command)


def read_stdin_bounded(fd=0, limit=protocol.MAX_REQUEST_BYTES, timeout=STDIN_TIMEOUT):
    deadline = time.monotonic() + timeout
    data = b''
    while len(data) <= limit:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise HostError('invalid_request', 'stdin timeout')
        ready, _, _ = select.select([fd], [], [], remaining)
        if not ready:
            raise HostError('invalid_request', 'stdin timeout')
        chunk = os.read(fd, limit + 1 - len(data))
        if not chunk:
            return data
        data += chunk
    raise HostError('invalid_request', 'request too large')


def recover_stale(state, lock_held):
    """
    Called while holding the deploy lock: a non-terminal status means the
    previous worker died. Mark it explicitly; never resume or rerun it.
    """
    status = state.read_status()
    if not lock_held or status is None or status['phase'] in protocol.TERMINAL_PHASES:
        return
    op = state.read_op(status['operation_id'])
    if op is None:
        op = {'operation_id': status['operation_id'], 'created_at': status['started_at']}
    if op.get('phase') in protocol.TERMINAL_PHASES:
        # The private record is authoritative (e.g. committed but the public
        # status write was lost): republish it, never downgrade it.
        phase = op['phase']
        if phase == 'recovery_required':
            state.mark_recovery(op['operation_id'])
        state.write_status(op, phase, op.get('error_code') if phase in protocol.ERROR_PHASES else None)
        return
    safe = status['phase'] in SAFE_PHASES and not op.get('maintenance_set') \
        and not op.get('app_stopped')
    op['phase'] = 'failed' if safe else 'recovery_required'
    op['error_code'] = 'interrupted'
    state.write_op(op)
    if not safe:
        state.mark_recovery(op['operation_id'])
    state.write_status(op, op['phase'], 'interrupted')


def same_request(op, request):
    return all(op.get(k) == request[k] for k in protocol.REQUEST_KEYS)


def accept(cfg, request, github, spawn, clock=now_utc):
    """
    Validate and launch. Return ``(accepted, error_code)``. ``spawn(op_id,
    lock_fd)`` must start the worker and return only after it signalled
    readiness (raising HostError otherwise).
    """
    state = State(cfg, clock)
    existing = state.read_op(request['operation_id'])
    if existing is not None:
        # Idempotent replay: never relaunch, the app re-reads status.
        if same_request(existing, request):
            return True, None
        return False, 'operation_conflict'
    lock_fd, _ = open_deploy_lock(cfg['private_dir'])
    try:
        if not try_lock(lock_fd):
            return False, 'busy'
        recover_stale(state, True)
        # A maintenance flag left by a terminal job (e.g. a committed update
        # whose gate release failed) needs the operator: run --recover.
        if state.recovery_pending() or state.maintenance_on():
            return False, 'recovery_required'
        if state.read_op(request['operation_id']) is not None:
            return False, 'operation_conflict'
        resolve_release(github, request)
        op = dict(request)
        op.update({'created_at': protocol.format_timestamp(clock()), 'phase': 'accepted'})
        state.write_op(op)
        state.write_status(op, 'accepted')
        try:
            spawn(request['operation_id'], lock_fd)
        except HostError:
            op.update({'phase': 'failed', 'error_code': 'launch_failed'})
            state.write_op(op)
            state.write_status(op, 'failed', 'launch_failed')
            return False, 'launch_failed'
        return True, None
    finally:
        os.close(lock_fd)


def spawn_worker(operation_id, lock_fd, script=None):
    """Detach a worker that inherits the locked descriptor; wait for its ready byte."""
    read_fd, write_fd = os.pipe()
    try:
        argv = [sys.executable, '-I', '-B', script or os.path.abspath(__file__),
                '--worker', operation_id, str(lock_fd), str(write_fd)]
        try:
            proc = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                pass_fds=(lock_fd, write_fd), start_new_session=True, close_fds=True,
                env={'PATH': SAFE_PATH, 'LANG': 'C', 'LC_ALL': 'C'}, cwd='/',
            )
        except OSError as exc:
            raise HostError('launch_failed', str(exc)) from None
        os.close(write_fd)
        write_fd = None
        ready, _, _ = select.select([read_fd], [], [], READY_TIMEOUT)
        signal_byte = os.read(read_fd, 1) if ready else b''
        if signal_byte != b'R':
            if proc.poll() is None:
                proc.kill()
            raise HostError('launch_failed', 'worker did not signal readiness')
    finally:
        os.close(read_fd)
        if write_fd is not None:
            os.close(write_fd)


def entry(stdin_fd=0, stdout=None, environ=None, config_path=CONFIG_PATH,
          trusted_uids=frozenset({0}), github_factory=GitHub, spawn=spawn_worker, euid=None):
    stdout = stdout or sys.stdout.buffer
    environ = os.environ if environ is None else environ
    operation_id = NULL_OPERATION

    def reply(accepted, code=None):
        stdout.write(protocol.build_ack(operation_id, accepted, None if accepted else code))
        stdout.flush()
        return 0 if accepted else 1

    if (os.geteuid() if euid is None else euid) != 0:
        return reply(False, 'not_root')
    if environ.get('SSH_ORIGINAL_COMMAND') != protocol.REMOTE_COMMAND:
        return reply(False, 'invalid_command')
    try:
        raw = read_stdin_bounded(stdin_fd)
        try:
            request = protocol.parse_request(raw)
        except protocol.ProtocolError:
            raise HostError('invalid_request') from None
        operation_id = request['operation_id']
        cfg = load_config(config_path, trusted_uids)
        token = read_token(cfg, trusted_uids)
        accepted, code = accept(cfg, request, github_factory(token), spawn)
        return reply(accepted, code)
    except HostError as exc:
        return reply(False, exc.code)
    except Exception:
        return reply(False, 'internal_error')


# --------------------------------------------------------------------------
# Worker (one deployment)

BACKUP_SCRIPT = r'''
import hashlib, json, os, shutil, sqlite3, stat, sys
name = sys.argv[1]
src = os.path.join('/source', name)
work = '/backup/work'
os.mkdir(work, 0o700)
for suffix in ('', '-wal', '-shm'):
    path = src + suffix
    if os.path.lexists(path):
        if not stat.S_ISREG(os.lstat(path).st_mode):
            raise SystemExit('unsafe source file')
        shutil.copyfile(path, os.path.join(work, name + suffix))
if not os.path.exists(os.path.join(work, name)):
    raise SystemExit('database missing')
out = os.path.join('/backup', name)
source = sqlite3.connect(os.path.join(work, name))
target = sqlite3.connect(out)
source.backup(target)
target.close()
source.close()
shutil.rmtree(work)
os.chmod(out, 0o600)
check = sqlite3.connect('file:' + out + '?mode=ro', uri=True)
rows = check.execute('PRAGMA integrity_check').fetchall()
check.close()
digest = hashlib.sha256()
with open(out, 'rb') as handle:
    for chunk in iter(lambda: handle.read(1 << 20), b''):
        digest.update(chunk)
ok = rows == [('ok',)]
print(json.dumps({'integrity': 'ok' if ok else 'failed', 'sha256': digest.hexdigest(),
                  'size': os.path.getsize(out)}))
sys.exit(0 if ok else 3)
'''


# Only the fields the helper needs: never the full inspect document, whose
# Config.Env carries application secrets.
INSPECT_FORMAT = ('{"Image":{{json .Image}},"Running":{{json .State.Running}},'
                  '"Labels":{{json .Config.Labels}},"Mounts":{{json .Mounts}}}')


def _json(result, what, code):
    """Strictly parse the whole (separately captured) stdout as one JSON value."""
    if not result.ok or result.truncated:
        raise HostError(code, f'{what} failed')
    try:
        return json.loads(result.stdout.decode('utf-8'), parse_constant=protocol._reject_constant)
    except (UnicodeDecodeError, ValueError):
        raise HostError(code, f'{what} returned invalid JSON') from None


def helper_name(kind, operation_id):
    """Fixed, operation-scoped name for a short-lived helper container."""
    if kind not in ('test', 'backup') or not protocol.is_operation_id(operation_id):
        raise HostError('internal_error', 'bad helper container')
    return f'{IMAGE_REPOSITORY}-{kind}-{operation_id}'


class HostOps:
    """Docker/Compose operations shared by a deployment and ``--recover``."""

    def __init__(self, cfg, runner, state, trusted_uids=frozenset({0})):
        self.cfg = cfg
        self.runner = runner
        self.state = state
        self.trusted_uids = trusted_uids
        self.docker = cfg['docker']

    def heartbeat(self):
        pass

    def note(self, text):
        note = getattr(self.runner, 'note', None)
        if note:
            note(text)

    def env(self):
        return base_env('/root')

    def run(self, argv, timeout, **kwargs):
        return self.runner.run(argv, self.env() if 'env' not in kwargs else kwargs.pop('env'),
                               timeout, tick=self.heartbeat, **kwargs)

    def compose(self, *args, override=None):
        argv = [self.docker, 'compose', '--project-name', self.cfg['project_name'],
                '--project-directory', self.cfg['project_dir'],
                '--env-file', self.cfg['env_file'], '-f', self.cfg['compose_file']]
        if override:
            argv += ['-f', override]
        return argv + list(args)

    def inspect_container(self, container_id):
        if not isinstance(container_id, str) or not CONTAINER_ID_RE.match(container_id):
            raise HostError('app_inspect_failed', 'bad container id')
        info = _json(self.run([self.docker, 'container', 'inspect', '--format', INSPECT_FORMAT, container_id],
                              self.cfg['command_timeout_seconds'], log=False), 'inspect', 'app_inspect_failed')
        if not isinstance(info, dict):
            raise HostError('app_inspect_failed', 'unexpected inspect output')
        labels = info.get('Labels') or {}
        if not isinstance(labels, dict) or labels.get('com.docker.compose.project') != self.cfg['project_name'] or \
                labels.get('com.docker.compose.service') != self.cfg['app_service']:
            raise HostError('app_inspect_failed', 'container is not the configured service')
        mounts = [m for m in info.get('Mounts') or [] if isinstance(m, dict)
                  and m.get('Destination') == self.cfg['volume_mount']]
        if len(mounts) != 1 or mounts[0].get('Type') != 'volume' or mounts[0].get('Name') != self.cfg['app_volume']:
            raise HostError('app_inspect_failed', 'data volume mismatch')
        image = info.get('Image')
        if not isinstance(image, str) or not IMAGE_ID_RE.match(image):
            raise HostError('app_inspect_failed', 'bad image id')
        return {'id': container_id, 'image': image, 'running': info.get('Running') is True,
                'revision': labels.get('org.opencontainers.image.revision')}

    def service_container(self, override=None):
        result = self.run(self.compose('ps', '--all', '--quiet', self.cfg['app_service'], override=override),
                          self.cfg['command_timeout_seconds'], log=False)
        ids = result.stdout.decode('ascii', 'replace').split() if result.ok and not result.truncated else None
        if not ids or len(ids) != 1:
            raise HostError('app_inspect_failed', 'expected exactly one app container')
        return self.inspect_container(ids[0])

    def resolve_image(self, ref):
        """Immutable image id a local tag (or id) currently resolves to."""
        if not isinstance(ref, str) or not (LOCAL_REF_RE.match(ref) or IMAGE_ID_RE.match(ref)):
            raise HostError('app_inspect_failed', 'bad image reference')
        info = _json(self.run([self.docker, 'image', 'inspect', '--format', '{{json .Id}}', ref],
                              self.cfg['command_timeout_seconds'], log=False), 'image inspect', 'app_inspect_failed')
        if not isinstance(info, str) or not IMAGE_ID_RE.match(info):
            raise HostError('app_inspect_failed', 'image id invalid')
        return info

    def remove_helper(self, name):
        """``docker rm --force`` one fixed helper name; True once it is gone."""
        timeout = self.cfg['command_timeout_seconds']
        try:
            self.run([self.docker, 'rm', '--force', name], timeout, log=False)
            probe = self.run([self.docker, 'container', 'inspect', '--format', '{{.Id}}', name], timeout, log=False)
            return not probe.ok
        except Exception:
            return False

    def remove_helpers(self, operation_id):
        return all([self.remove_helper(helper_name(kind, operation_id)) for kind in ('test', 'backup')])

    def start_previous(self, op):
        """
        Restart the recorded pre-update container. Only valid while no
        candidate was ever started (database untouched). Verifies identity,
        image and that it is the sole service container.
        """
        old, image = op.get('previous_container'), op.get('previous_image_id')
        if not isinstance(old, str) or not CONTAINER_ID_RE.match(old) or \
                not isinstance(image, str) or not IMAGE_ID_RE.match(image):
            return False
        timeout = self.cfg['command_timeout_seconds']
        try:
            if self.inspect_container(old)['image'] != image or self.service_container()['id'] != old:
                return False
            return self.run([self.docker, 'start', old], timeout).ok and \
                self.run([self.docker, 'update', '--restart', self.cfg['restart_policy'], old], timeout).ok and \
                self.inspect_container(old)['running']
        except HostError:
            return False


class Deployment(HostOps):
    def __init__(self, cfg, operation_id, runner, clock=now_utc, sleep=time.sleep, monotonic=time.monotonic,
                 trusted_uids=frozenset({0})):
        super().__init__(cfg, runner, State(cfg, clock), trusted_uids)
        self.op = self.state.read_op(operation_id)
        if self.op is None or self.op.get('phase') != 'accepted':
            raise HostError('internal_error', 'operation record missing or already run')
        protocol.validate_request({k: self.op.get(k) for k in protocol.REQUEST_KEYS})
        self.sleep = sleep
        self.monotonic = monotonic
        self.commit = self.op['commit']
        # Unique per operation; the immutable id is recorded after the build.
        self.image = f'{IMAGE_REPOSITORY}:{self.commit}-{operation_id.replace("-", "")}'
        self.staging = os.path.join(ensure_private_dir(cfg['private_dir'], 'staging'), operation_id)
        self.admission_fd = None
        self.override = None
        self.outcome = None

    # helpers
    def phase(self, phase, error_code=None, **fields):
        self.op.update(fields)
        self.op['phase'] = phase
        if error_code:
            self.op['error_code'] = error_code
        self.state.write_op(self.op)
        self.state.write_status(self.op, phase, error_code)

    def heartbeat(self):
        self.state.write_status(self.op, self.op['phase'])

    def warn(self, name, exc=None):
        """Post-commit problems: private record and log only, never a failure."""
        self.op.setdefault('warnings', []).append(name)
        self.note(f'[warning {name}: {type(exc).__name__ if exc else ""}]\n')

    # phases
    def execute(self):
        """Run the deployment; return True only for a committed update."""
        try:
            self.preflight()
            self.phase('preparing')
            self.fetch()
            self.phase('building')
            self.build()
            self.phase('testing')
            self.test()
            self.phase('quiescing')
            container = self.inspect_app()
            self.quiesce()
            self.stop_app(container)
            self.phase('backing_up')
            self.backup(container)
            self.phase('replacing')
            self.replace()
            self.phase('starting')
            new_container = self.wait_started()
            self.phase('checking')
            self.check_ready(new_container)
            self.finish(new_container)
        except Exception as exc:
            code = exc.code if isinstance(exc, HostError) else 'internal_error'
            detail = exc.detail if isinstance(exc, HostError) else type(exc).__name__
            self.note(f'[error {code}: {detail}]\n')
            if self.op.get('committed'):
                self.warn('post_commit_error', exc)
                self._save_op_quietly()
            else:
                self.safe_fail(code)
        finally:
            self.cleanup_staging()
            if self.admission_fd is not None:
                os.close(self.admission_fd)
                self.admission_fd = None
        if self.outcome is None:
            self.outcome = bool(self.op.get('committed'))
        return self.outcome

    def preflight(self):
        # The env file must be rewritable before anything touches the app.
        _, _, value = read_env_file(self.cfg, self.trusted_uids)
        self.op['previous_env_image'] = value
        self.state.write_op(self.op)

    def fetch(self):
        token = read_token(self.cfg, self.trusted_uids)
        shutil.rmtree(self.staging, ignore_errors=True)
        os.mkdir(self.staging, 0o700)
        home = os.path.join(self.staging, 'home')
        src = os.path.join(self.staging, 'src')
        os.mkdir(home, 0o700)
        env = git_env(home, token)
        redact = [token] if token else []
        if token:
            redact.append(base64.b64encode(f'x-access-token:{token}'.encode()).decode())
        git = self.cfg['git']
        tag = self.op['tag']
        timeout = self.cfg['fetch_timeout_seconds']
        steps = [
            [git, 'init', '-q', '--template=', src],
            [git, '-C', src, 'fetch', '-q', '--no-tags', '--no-recurse-submodules', '--depth', '1',
             '--', REPO_URL, f'+refs/tags/{tag}:refs/tags/{tag}'],
        ]
        for argv in steps:
            if not self.run(argv, timeout, env=env, redact=redact).ok:
                raise HostError('fetch_failed', 'git fetch failed')
        result = self.run([git, '-C', src, 'rev-parse', '--verify', '--end-of-options',
                           f'refs/tags/{tag}^{{commit}}'], timeout, env=env, redact=redact)
        if not result.ok or result.stdout.strip().decode('ascii', 'replace') != self.commit:
            raise HostError('release_mismatch', 'fetched tag does not match pinned commit')
        if not self.run([git, '-C', src, '-c', 'advice.detachedHead=false', 'checkout', '-q',
                         '--detach', self.commit], timeout, env=env, redact=redact).ok:
            raise HostError('fetch_failed', 'checkout failed')
        shutil.rmtree(os.path.join(src, '.git'))
        shutil.rmtree(home)
        dockerfile = os.path.join(src, 'Dockerfile')
        if not os.path.isfile(dockerfile) or os.path.islink(dockerfile):
            raise HostError('fetch_failed', 'release has no Dockerfile')
        self.src = src

    def build(self):
        # A timed-out build only kills the docker CLI process group; BuildKit
        # may leave dangling build cache, never a tagged or running image.
        result = self.run([self.docker, 'build', '--build-arg', f'APP_COMMIT={self.commit}',
                           '--label', f'org.opencontainers.image.revision={self.commit}',
                           '--label', f'{OPERATION_LABEL}={self.op["operation_id"]}',
                           '--tag', self.image, '--file', os.path.join(self.src, 'Dockerfile'), self.src],
                          self.cfg['build_timeout_seconds'])
        if not result.ok:
            raise HostError('build_failed', 'docker build failed')
        try:
            info = self.resolve_image(self.image)
        except HostError:
            raise HostError('build_failed', 'candidate image id invalid') from None
        self.op.update({'candidate_image_ref': self.image, 'candidate_image_id': info})
        self.state.write_op(self.op)

    def verify_candidate_ref(self, code):
        """The mutable tag must still name the recorded immutable id."""
        try:
            current = self.resolve_image(self.image)
        except HostError:
            current = None
        if current != self.op['candidate_image_id']:
            raise HostError(code, 'candidate tag no longer resolves to the built image')

    def helper_argv(self, kind):
        name = helper_name(kind, self.op['operation_id'])
        if not self.remove_helper(name):
            raise HostError('tests_failed' if kind == 'test' else 'backup_failed', 'stale helper container')
        return name, [self.docker, 'run', '--rm', '--name', name,
                      '--label', f'{OPERATION_LABEL}={self.op["operation_id"]}', '--pull', 'never',
                      '--network', 'none', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges']

    def test(self):
        name, argv = self.helper_argv('test')
        argv += ['--tmpfs', '/app/db:rw,mode=1777',
                 '-e', 'DJANGO_DEBUG=true', '-e', 'DJANGO_SECRET_KEY=test-only',
                 '--entrypoint', 'python', self.op['candidate_image_id'], 'manage.py', 'test', '--noinput']
        try:
            result = self.run(argv + list(self.cfg['test_labels']), self.cfg['test_timeout_seconds'])
        finally:
            gone = self.remove_helper(name)
        if not result.ok:
            raise HostError('tests_failed', 'candidate tests failed')
        if not gone:
            raise HostError('tests_failed', 'test container not removed')

    def inspect_app(self):
        container = self.service_container()
        if not container['running']:
            raise HostError('app_inspect_failed', 'app is not running')
        volume = _json(self.run([self.docker, 'volume', 'inspect', '--format', '{{json .Labels}}',
                                 self.cfg['app_volume']], self.cfg['command_timeout_seconds'], log=False),
                       'volume inspect', 'app_inspect_failed')
        if not isinstance(volume, dict) or volume.get('com.docker.compose.project') != self.cfg['project_name']:
            raise HostError('app_inspect_failed', 'volume not owned by the compose project')
        revision = container['revision'] if protocol.is_commit(container.get('revision')) else None
        self.op.update({'previous_container': container['id'], 'previous_image_id': container['image'],
                        'previous_commit': revision})
        self.state.write_op(self.op)
        return container

    def quiesce(self):
        lock_path = self.state.admission_lock_path(create=False)
        self.op['maintenance_set'] = True
        self.state.write_op(self.op)
        self.state.set_maintenance(True)
        fd = os.open(lock_path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0))
        deadline = self.monotonic() + self.cfg['admission_timeout_seconds']
        last = self.monotonic()
        while not try_lock(fd):
            if self.monotonic() >= deadline:
                os.close(fd)
                raise HostError('app_busy', 'admitted work did not drain')
            if self.monotonic() - last >= HEARTBEAT_SECONDS:
                self.heartbeat()
                last = self.monotonic()
            self.sleep(0.2)
        self.admission_fd = fd

    def stop_app(self, container):
        timeout = self.cfg['command_timeout_seconds']
        # Recorded before the first change: any failure from here restores
        # (start + restart policy) the previous container.
        self.op['app_stopped'] = True
        self.state.write_op(self.op)
        if not self.run([self.docker, 'update', '--restart', 'no', container['id']], timeout).ok:
            raise HostError('stop_failed', 'could not disable restart')
        result = self.run(self.compose('stop', '--timeout', str(self.cfg['stop_timeout_seconds']),
                                       self.cfg['app_service']),
                          self.cfg['stop_timeout_seconds'] + timeout)
        if not result.ok or self.inspect_container(container['id'])['running']:
            raise HostError('stop_failed', 'app did not stop')

    def backup(self, container):
        backups = ensure_private_dir(self.cfg['private_dir'], 'backups')
        stamp = self.state.clock().strftime('%Y%m%dT%H%M%SZ')
        directory = os.path.join(backups, f'{stamp}-{self.op["operation_id"]}')
        os.mkdir(directory, 0o700)
        self.op['backup_dir'] = directory
        name, argv = self.helper_argv('backup')
        argv += ['--cap-add', 'DAC_READ_SEARCH', '--user', '0:0', '--entrypoint', 'python',
                 '--mount', f'type=volume,src={self.cfg["app_volume"]},dst=/source,readonly',
                 '--mount', f'type=bind,src={directory},dst=/backup',
                 container['image'], '-I', '-c', BACKUP_SCRIPT, self.cfg['db_filename']]
        try:
            result = self.run(argv, self.cfg['backup_timeout_seconds'])
        finally:
            # Never start the candidate while a backup container may still run.
            gone = self.remove_helper(name)
        if not gone:
            raise HostError('backup_failed', 'backup container not removed')
        report = _json(result, 'backup', 'backup_failed')
        if not isinstance(report, dict) or report.get('integrity') != 'ok':
            raise HostError('backup_failed', 'database backup failed')
        manifest = {
            'operation_id': self.op['operation_id'], 'created_at': protocol.format_timestamp(self.state.clock()),
            'database': self.cfg['db_filename'], 'volume': self.cfg['app_volume'],
            'sha256': report.get('sha256'), 'size': report.get('size'), 'integrity': 'ok',
            'contents': 'sqlite database only; caches and static files are rebuildable',
            'previous_container': container['id'], 'previous_image_id': container['image'],
            'previous_commit': self.op.get('previous_commit'), 'target_commit': self.commit,
            'target_image': self.image, 'target_image_id': self.op['candidate_image_id'],
            'previous_env_image': self.op.get('previous_env_image'), 'compose_file': self.cfg['compose_file'],
        }
        atomic_write(directory, 'manifest.json', json.dumps(manifest, indent=1, sort_keys=True).encode(), 0o600)
        self.op['backup'] = {'dir': directory, 'sha256': manifest['sha256']}
        self.state.write_op(self.op)

    def replace(self):
        # Still before any candidate start: a moved tag restores the old app.
        self.verify_candidate_ref('start_failed')
        self.state.write_target(self.op['operation_id'], self.commit)
        self.op['target_written'] = True
        # Unique local tag (verified above, and the container's image id is
        # checked after start); no restart until healthy.
        override = {'services': {self.cfg['app_service']: {'image': self.image, 'restart': 'no'}}}
        name = f'override-{self.op["operation_id"]}.json'
        atomic_write(self.cfg['private_dir'], name, json.dumps(override).encode(), 0o600)
        self.override = os.path.join(self.cfg['private_dir'], name)
        # From here the schema may change: never boot the old image automatically.
        self.op.update({'start_attempted': True, 'override': self.override})
        self.state.write_op(self.op)
        result = self.run(self.compose('up', '--detach', '--no-build', '--pull', 'never', '--no-deps',
                                       '--force-recreate', self.cfg['app_service'], override=self.override),
                          self.cfg['command_timeout_seconds'])
        if not result.ok:
            raise HostError('start_failed', 'compose up failed')

    def wait_started(self):
        container = self.service_container(self.override)
        if container['image'] != self.op['candidate_image_id']:
            raise HostError('start_failed', 'unexpected image running')
        self.op['new_container'] = container['id']
        self.state.write_op(self.op)
        return container

    def readiness(self, container):
        result = self.run(self.compose('exec', '-T', self.cfg['app_service'], 'python', 'manage.py',
                                       'update_readiness', '--commit', self.commit,
                                       '--operation', self.op['operation_id'], override=self.override),
                          self.cfg['command_timeout_seconds'])
        if not result.ok or result.truncated or len(result.stdout) > MAX_READINESS_BYTES:
            return False
        try:
            obj = json.loads(result.stdout.decode('utf-8').strip())
        except (UnicodeDecodeError, ValueError):
            return False
        return obj == {'ready': True, 'commit': self.commit, 'operation_id': self.op['operation_id']}

    def check_ready(self, container):
        deadline = self.monotonic() + self.cfg['start_timeout_seconds']
        while True:
            if not self.inspect_container(container['id'])['running']:
                raise HostError('start_failed', 'candidate exited')
            if self.readiness(container):
                return
            if self.monotonic() >= deadline:
                raise HostError('readiness_timeout', 'candidate not ready in time')
            self.heartbeat()
            self.sleep(self.cfg['readiness_interval_seconds'])

    def finish(self, container):
        timeout = self.cfg['command_timeout_seconds']
        if not self.run([self.docker, 'update', '--restart', self.cfg['restart_policy'], container['id']], timeout).ok:
            raise HostError('start_failed', 'could not restore restart policy')
        info = self.inspect_container(container['id'])
        if not info['running'] or info['image'] != self.op['candidate_image_id']:
            raise HostError('start_failed', 'candidate stopped')
        # The env file names the tag, so it must still resolve to the id that
        # is running. Desired state first: a later operator `compose up
        # --no-build` must keep this image. Then the durable commit point.
        self.verify_candidate_ref('start_failed')
        write_env_image(self.cfg, self.trusted_uids, self.image)
        self.op.update({'env_image': self.image, 'env_image_id': self.op['candidate_image_id']})
        self.op.pop('error_code', None)
        self.op.update({'phase': 'complete', 'committed': True})
        self.state.write_op(self.op)
        # Committed: nothing below may fail the update or stop the candidate.
        steps = (
            ('status_write_failed', lambda: self.state.write_status(self.op, 'complete')),
            ('maintenance_release_failed', self.release_maintenance),
            ('prune_failed', self.prune_backups),
            ('log_prune_failed', lambda: prune_logs(self.cfg['private_dir'], self.op['operation_id'])),
        )
        for name, step in steps:
            try:
                step()
            except Exception as exc:
                if name == 'maintenance_release_failed':
                    self.op['maintenance_stuck'] = True
                self.warn(name, exc)
        self._save_op_quietly()

    def _save_op_quietly(self):
        try:
            self.state.write_op(self.op)
        except Exception as exc:
            self.note(f'[warning op_write_failed: {type(exc).__name__}]\n')

    def release_maintenance(self):
        if self.admission_fd is not None:
            os.close(self.admission_fd)
            self.admission_fd = None
        self.state.set_maintenance(False)
        self.op['maintenance_set'] = False
        self.op.pop('maintenance_stuck', None)
        self.state.write_op(self.op)

    def safe_fail(self, code):
        """``fail`` with a durable fallback: never silently report success."""
        try:
            self.fail(code)
            return
        except Exception as exc:
            self.note(f'[error fail_handler: {type(exc).__name__}]\n')
        self.outcome = False
        self.op.update({'phase': 'recovery_required', 'error_code': code})
        for step in (lambda: self.state.mark_recovery(self.op['operation_id']),
                     lambda: self.state.write_op(self.op),
                     lambda: self.state.write_status(self.op, 'recovery_required', code)):
            try:
                step()
            except Exception:
                pass
        try:
            sys.stderr.write('versus-update: failure handling failed; recovery required, run --recover as root\n')
        except Exception:
            pass

    def fail(self, code):
        if self.op.get('committed'):
            return  # a committed healthy app is never downgraded or stopped
        timeout = self.cfg['command_timeout_seconds']
        if self.op.get('start_attempted'):
            # Schema state is uncertain: stop the candidate, stay in maintenance.
            self.state.mark_recovery(self.op['operation_id'])
            try:
                self.run(self.compose('stop', self.cfg['app_service'], override=self.override),
                         self.cfg['stop_timeout_seconds'] + timeout)
            except Exception:
                pass
            self.phase('recovery_required', code)
            return
        if self.op.get('app_stopped'):
            # Before any candidate start the old image and database are intact.
            if not self.start_previous(self.op):
                self.state.mark_recovery(self.op['operation_id'])
                self.phase('recovery_required', code)
                return
        if self.op.get('target_written'):
            remove_file(self.cfg['state_dir'], protocol.TARGET_FILE)
        if self.op.get('maintenance_set') or self.admission_fd is not None:
            self.release_maintenance()
        self.phase('failed', code)

    def cleanup_staging(self):
        shutil.rmtree(self.staging, ignore_errors=True)

    def prune_backups(self):
        backups = os.path.join(self.cfg['private_dir'], 'backups')
        current = self.op.get('backup_dir')
        entries = sorted(
            name for name in os.listdir(backups)
            if re.fullmatch(r'\d{8}T\d{6}Z-[0-9a-f-]{36}', name)
        )
        for name in entries[:-self.cfg['backup_retention']]:
            path = os.path.join(backups, name)
            st = os.lstat(path)
            if path != current and stat.S_ISDIR(st.st_mode):
                shutil.rmtree(path)


LOG_NAME_RE = re.compile(r'\A[0-9a-f-]{36}\.log\Z')


def prune_logs(private_dir, current_operation=None, keep=LOG_RETENTION):
    """Keep the newest ``keep`` operation logs (each capped at MAX_LOG_BYTES)."""
    logs = os.path.join(private_dir, 'logs')
    if not os.path.isdir(logs):
        return
    entries = []
    for name in os.listdir(logs):
        path = os.path.join(logs, name)
        st = os.lstat(path)
        if LOG_NAME_RE.match(name) and stat.S_ISREG(st.st_mode) and name != f'{current_operation}.log':
            entries.append((st.st_mtime, name))
    entries.sort()
    for _, name in entries[:max(len(entries) - (keep - 1), 0)]:
        os.unlink(os.path.join(logs, name))


# --------------------------------------------------------------------------
# Operator commands (root, manual; never reachable through the forced command)


def recovery_instructions(cfg, op, out):
    op = op or {}
    print('Manual recovery required. The previous version is NOT started automatically: a candidate\n'
          'may already have migrated the database. Steps:\n'
          '  1. Inspect the app container and the private operation record and log.\n'
          '  2. Fix forward, or restore the pre-update backup manually (stop the app first).\n'
          '  3. Once the app is verified healthy, remove the recovery marker and the maintenance flag.',
          file=out)
    for label, value in (('operation', op.get('operation_id')), ('backup', op.get('backup_dir')),
                         ('previous image', op.get('previous_image_id')),
                         ('candidate image', op.get('candidate_image_id')),
                         ('candidate tag', op.get('candidate_image_ref')),
                         ('env image before update', op.get('previous_env_image')),
                         ('recovery marker', os.path.join(cfg['private_dir'], RECOVERY_MARKER)),
                         ('maintenance flag', os.path.join(cfg['state_dir'], protocol.MAINTENANCE_FILE))):
        if value:
            print(f'  {label}: {value}', file=out)


def recover(cfg, runner, trusted_uids=frozenset({0}), out=None, clock=now_utc):
    """
    Operator-only recovery. Returns 0 when nothing is pending or the previous
    version was verifiably restored, 1 when manual work is needed. Idempotent;
    never runs while a worker holds the deployment lock.
    """
    out = out or sys.stdout
    state = State(cfg, clock)
    lock_fd, _ = open_deploy_lock(cfg['private_dir'])
    try:
        if not try_lock(lock_fd):
            print('busy: a deployment worker is active; retry after it finishes', file=out)
            return 1
        recover_stale(state, True)
        ops = HostOps(cfg, runner, state, trusted_uids)
        status = state.read_status()
        marker = state.recovery_operation()
        operation_id = marker or (status['operation_id'] if status else None)
        op = state.read_op(operation_id) if operation_id else None
        if operation_id and not ops.remove_helpers(operation_id):
            print('warning: could not confirm removal of helper containers', file=out)
        if marker is None:
            if not state.maintenance_on():
                print('no recovery required', file=out)
                return 0
            # Gate left by a committed update whose release failed.
            if op and op.get('committed') and committed_state_ok(cfg, ops, op, trusted_uids):
                state.set_maintenance(False)
                op['maintenance_set'] = False
                op.pop('maintenance_stuck', None)
                state.write_op(op)
                print('maintenance flag cleared; committed version is running', file=out)
                return 0
            print('maintenance flag set without a verifiable committed update', file=out)
            recovery_instructions(cfg, op, out)
            return 1
        if op is None:
            print('recovery marker does not name a readable operation', file=out)
            recovery_instructions(cfg, op, out)
            return 1
        if op.get('start_attempted') or op.get('committed'):
            print(f'operation {op["operation_id"]}: candidate start was attempted', file=out)
            recovery_instructions(cfg, op, out)
            return 1
        if not ops.start_previous(op):
            print('previous container could not be verified and restarted', file=out)
            recovery_instructions(cfg, op, out)
            return 1
        # Verified: the pre-update container runs its recorded image.
        remove_file(cfg['state_dir'], protocol.TARGET_FILE)
        state.set_maintenance(False)
        state.clear_recovery()
        code = op.get('error_code') or 'interrupted'
        op.update({'phase': 'failed', 'error_code': code, 'maintenance_set': False, 'recovered': True})
        state.write_op(op)
        state.write_status(op, 'failed', code)
        print(f'operation {op["operation_id"]}: previous version restored and running', file=out)
        return 0
    finally:
        os.close(lock_fd)


def committed_state_ok(cfg, ops, op, trusted_uids):
    """
    The env file still names the committed tag, that tag resolves to the
    recorded immutable id, and the running service container uses that id.
    """
    expected = op.get('candidate_image_id')
    try:
        env_value = read_env_file(cfg, trusted_uids)[2]
        current = ops.service_container()
        return isinstance(expected, str) and IMAGE_ID_RE.match(expected) is not None and \
            env_value == op.get('env_image') and ops.resolve_image(env_value) == expected and \
            current['running'] and current['image'] == expected
    except HostError:
        return False


def initialize(cfg, out=None, clock=now_utc):
    """Root bootstrap: create private dirs and admission.lock. Idempotent."""
    out = out or sys.stdout
    lock_fd, _ = open_deploy_lock(cfg['private_dir'])
    try:
        if not try_lock(lock_fd):
            print('busy: a deployment worker is active', file=out)
            return 1
        try:
            status = protocol.read_status(cfg['state_dir'])
        except protocol.ProtocolError:
            print('status.json is unreadable; run --recover', file=out)
            return 1
        if status is not None and status['phase'] not in protocol.TERMINAL_PHASES:
            print('an interrupted operation exists; run --recover first', file=out)
            return 1
        state = State(cfg, clock)
        if state.recovery_pending():
            print('recovery required; run --recover first', file=out)
            return 1
        for name in ('staging', 'backups', 'logs'):
            ensure_private_dir(cfg['private_dir'], name)
        state.admission_lock_path(create=True)
        print('initialized', file=out)
        return 0
    finally:
        os.close(lock_fd)


def _recover_runner(cfg):
    logs = ensure_private_dir(cfg['private_dir'], 'logs')
    path = os.path.join(logs, 'recover.log')
    try:
        if os.lstat(path).st_size > MAX_LOG_BYTES:
            os.unlink(path)
    except FileNotFoundError:
        pass
    return Runner(path)


def worker(argv, config_path=CONFIG_PATH, trusted_uids=frozenset({0})):
    if len(argv) != 3 or not protocol.is_operation_id(argv[0]) or \
            not argv[1].isdigit() or not argv[2].isdigit():
        return 2
    operation_id, lock_fd, ready_fd = argv[0], int(argv[1]), int(argv[2])
    os.umask(0o077)
    try:
        cfg = load_config(config_path, trusted_uids)
        lock_path = os.path.join(cfg['private_dir'], 'deploy.lock')
        if not holds_lock(lock_fd, lock_path):
            return 2
        logs = ensure_private_dir(cfg['private_dir'], 'logs')
        try:
            prune_logs(cfg['private_dir'], operation_id)
        except OSError:
            pass
        runner = Runner(os.path.join(logs, operation_id + '.log'))
        deployment = Deployment(cfg, operation_id, runner, trusted_uids=trusted_uids)
    except Exception:
        os.close(ready_fd)
        return 2
    os.write(ready_fd, b'R')
    os.close(ready_fd)
    ok = deployment.execute()
    os.close(lock_fd)
    return 0 if ok else 1


WRAPPER_RE = re.compile(r'\A#!/bin/sh\nexec (/[A-Za-z0-9/._-]{1,4095}) -I -B (/[A-Za-z0-9/._-]{1,4095}) "\$@"\n\Z')


def interpreter_target(path, trusted_uids):
    """
    Verify an interpreter path: its directory chain is trusted with no
    symlinks; the file itself may be one symlink (e.g. Debian's
    ``/usr/bin/python3 -> python3.11``) whose dereferenced target must be a
    trusted, symlink-free, executable regular file. Returns the real file.
    """
    if not isinstance(path, str) or not os.path.isabs(path):
        raise HostError('config_error', 'interpreter path not absolute')
    verify_trusted_path(os.path.dirname(path), trusted_uids, 'dir')
    target = path
    if stat.S_ISLNK(os.lstat(path).st_mode):
        target = os.path.normpath(os.path.join(os.path.dirname(path), os.readlink(path)))
    verify_trusted_path(target, trusted_uids, 'file')  # rejects a second hop
    if not os.access(target, os.X_OK):
        raise HostError('config_error', f'interpreter not executable: {target}')
    return target


def verify_installation(trusted_uids, script, package_file, protocol_file, wrapper, install_dir, executable):
    """
    Pure check of the installed code chain, all paths injected. Verifies the
    exact files that are running (never the cwd or a dereferenced path), the
    fixed wrapper and the interpreter. It cannot verify the Python standard
    library or ``/bin/sh``.
    """
    verify_trusted_path(install_dir, trusted_uids, 'dir')
    for name, path in (('host.py', script), ('__init__.py', package_file), ('protocol.py', protocol_file)):
        if not isinstance(path, str) or not os.path.isabs(path) or path != os.path.join(install_dir, name):
            raise HostError('config_error', f'{name} is not loaded from {install_dir}: {path!r}')
        verify_trusted_path(path, trusted_uids, 'file')
    if os.path.lexists(os.path.join(install_dir, '__pycache__')):
        raise HostError('config_error', f'remove {install_dir}/__pycache__')
    data = read_trusted_file(wrapper, trusted_uids, 4096)
    if not os.lstat(wrapper).st_mode & 0o100:
        raise HostError('config_error', f'wrapper not executable: {wrapper}')
    try:
        match = WRAPPER_RE.match(data.decode('ascii'))
    except UnicodeDecodeError:
        match = None
    if not match or match.group(2) != script:
        raise HostError('config_error', f'wrapper content is not the documented two lines: {wrapper}')
    if interpreter_target(match.group(1), trusted_uids) != interpreter_target(executable, trusted_uids):
        raise HostError('config_error', 'running interpreter is not the wrapper interpreter')


def installed_paths():
    """The real values for ``verify_installation`` in an installed helper."""
    return {'script': __file__, 'package_file': getattr(sys.modules.get('deployment'), '__file__', None),
            'protocol_file': protocol.__file__, 'wrapper': WRAPPER_PATH, 'install_dir': INSTALL_DIR,
            'executable': sys.executable}


def check(config_path=CONFIG_PATH, trusted_uids=frozenset({0}), installation=None):
    """Read-only validation; never creates or changes anything."""
    try:
        verify_installation(trusted_uids, **(installed_paths() if installation is None else installation))
        cfg = load_config(config_path, trusted_uids)
        read_env_file(cfg, trusted_uids)
        admission_lock(cfg['state_dir'], create=False)
        read_token(cfg, trusted_uids)
    except HostError as exc:
        print(f'config invalid: {exc.detail or exc.code}', file=sys.stderr)
        return 1
    print('config ok')
    return 0


def operator(command, config_path=CONFIG_PATH, trusted_uids=frozenset({0}), runner=None, out=None):
    os.umask(0o077)
    try:
        cfg = load_config(config_path, trusted_uids)
        if command == '--initialize':
            read_env_file(cfg, trusted_uids)
            return initialize(cfg, out)
        return recover(cfg, runner or _recover_runner(cfg), trusted_uids, out)
    except HostError as exc:
        print(f'{command[2:]} failed: {exc.detail or exc.code}', file=sys.stderr)
        return 1


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        return entry()
    if argv[0] == '--worker' and os.geteuid() == 0:
        return worker(argv[1:])
    if argv == ['--check'] and os.geteuid() == 0:
        return check()
    if argv in (['--initialize'], ['--recover']) and os.geteuid() == 0:
        return operator(argv[0])
    return 2


if __name__ == '__main__':
    sys.exit(main())
