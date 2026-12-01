"""
Wire and state-file contract between the Versus app and the NAS host helper.

Pure standard library. The app imports it to build requests and read public
state; the root-installed host helper (later ``deployment/host.py``) imports
the same definitions and must re-validate everything it receives.

Request (app -> host, JSON on the SSH forced command's stdin, at most
``MAX_REQUEST_BYTES``)::

    {"operation_id": "<canonical lowercase UUID>", "release_id": <int > 0>,
     "tag": "<v?N.N.N>", "commit": "<40 lowercase hex>"}

Acknowledgement (host -> app, one JSON line on stdout, at most
``MAX_ACK_BYTES``)::

    {"operation_id": "<same>", "accepted": true}
    {"operation_id": "<same>", "accepted": false, "error_code": "<code>"}

State directory (``VERSUS_UPDATE_STATE_DIR`` in the app, mounted read-only at
``/run/versus-update``; host-owned and authoritative):

* ``status.json``    public status (Caddy may serve it), see ``parse_status``.
* ``maintenance``    flag file: present while the app must refuse writes.
* ``admission.lock`` lock file pre-created by the host for the write gate.
* ``target.json``    private ``{"operation_id", "commit"}`` the new app
                     version checks for readiness. Never served by Caddy.
"""

import json
import os
import re
import stat
import uuid
from datetime import datetime, timezone

REPOSITORY = 'adrgod/Versus_platform'
REMOTE_COMMAND = 'versus-update'
STATUS_URL_PATH = '/_update/'

STATUS_FILE = 'status.json'
MAINTENANCE_FILE = 'maintenance'
ADMISSION_LOCK_FILE = 'admission.lock'
TARGET_FILE = 'target.json'

MAX_REQUEST_BYTES = 1024
MAX_ACK_BYTES = 1024
MAX_STATE_FILE_BYTES = 4096

# Only plain stable versions are deployable: optional "v", three numeric parts.
TAG_RE = re.compile(r'\Av?(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\Z')
COMMIT_RE = re.compile(r'\A[0-9a-f]{40}\Z')
ERROR_CODE_RE = re.compile(r'\A[a-z][a-z0-9_]{0,63}\Z')
MAX_RELEASE_ID = 2**53 - 1

PHASES = (
    'accepted',
    'preparing',
    'building',
    'testing',
    'quiescing',
    'backing_up',
    'replacing',
    'starting',
    'checking',
    'complete',
    'failed',
    'recovery_required',
)
TERMINAL_PHASES = frozenset({'complete', 'failed', 'recovery_required'})
ERROR_PHASES = frozenset({'failed', 'recovery_required'})

REQUEST_KEYS = frozenset({'operation_id', 'release_id', 'tag', 'commit'})
STATUS_KEYS = frozenset({'operation_id', 'phase', 'started_at', 'updated_at'})
TARGET_KEYS = frozenset({'operation_id', 'commit'})


class ProtocolError(ValueError):
    """A message or state file does not match the contract."""


def is_operation_id(value):
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


def new_operation_id():
    return str(uuid.uuid4())


def is_tag(value):
    return isinstance(value, str) and TAG_RE.match(value) is not None


def is_commit(value):
    return isinstance(value, str) and COMMIT_RE.match(value) is not None


def is_release_id(value):
    # bool is an int subclass; never accept True as release 1.
    return type(value) is int and 0 < value <= MAX_RELEASE_ID


def is_error_code(value):
    return isinstance(value, str) and ERROR_CODE_RE.match(value) is not None


def _loads_object(data, limit):
    if isinstance(data, str):
        data = data.encode('utf-8')
    if not isinstance(data, (bytes, bytearray)) or len(data) > limit:
        raise ProtocolError('message too large or not bytes')
    try:
        obj = json.loads(bytes(data).decode('utf-8'), parse_constant=_reject_constant)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError('invalid JSON') from exc
    if not isinstance(obj, dict):
        raise ProtocolError('expected a JSON object')
    return obj


def _reject_constant(name):
    raise ProtocolError(f'non-standard JSON constant {name}')


def _dumps(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':')).encode('ascii')


def validate_request(obj):
    if not isinstance(obj, dict) or set(obj) != REQUEST_KEYS:
        raise ProtocolError('request keys mismatch')
    if not is_operation_id(obj['operation_id']):
        raise ProtocolError('invalid operation_id')
    if not is_release_id(obj['release_id']):
        raise ProtocolError('invalid release_id')
    if not is_tag(obj['tag']):
        raise ProtocolError('invalid tag')
    if not is_commit(obj['commit']):
        raise ProtocolError('invalid commit')
    return dict(obj)


def build_request(operation_id, release_id, tag, commit):
    obj = validate_request(
        {'operation_id': operation_id, 'release_id': release_id, 'tag': tag, 'commit': commit}
    )
    data = _dumps(obj)
    if len(data) > MAX_REQUEST_BYTES:
        raise ProtocolError('request too large')
    return data


def parse_request(data):
    return validate_request(_loads_object(data, MAX_REQUEST_BYTES))


def build_ack(operation_id, accepted, error_code=None):
    if not is_operation_id(operation_id) or type(accepted) is not bool:
        raise ProtocolError('invalid ack')
    obj = {'operation_id': operation_id, 'accepted': accepted}
    if accepted:
        if error_code is not None:
            raise ProtocolError('accepted ack has no error_code')
    else:
        if not is_error_code(error_code):
            raise ProtocolError('rejection needs an error_code')
        obj['error_code'] = error_code
    return _dumps(obj) + b'\n'


def parse_ack(data, expected_operation_id):
    """Return ``(accepted, error_code)``; raise ProtocolError on anything else."""
    if isinstance(data, (bytes, bytearray)):
        data = bytes(data).strip()
    obj = _loads_object(data, MAX_ACK_BYTES)
    if obj.get('operation_id') != expected_operation_id or not is_operation_id(expected_operation_id):
        raise ProtocolError('ack for a different operation')
    accepted = obj.get('accepted')
    if accepted is True and set(obj) == {'operation_id', 'accepted'}:
        return True, None
    if accepted is False and set(obj) == {'operation_id', 'accepted', 'error_code'}:
        if is_error_code(obj['error_code']):
            return False, obj['error_code']
    raise ProtocolError('malformed ack')


def format_timestamp(moment):
    """UTC ``YYYY-MM-DDTHH:MM:SSZ`` from an aware datetime."""
    if moment.tzinfo is None:
        raise ProtocolError('timestamp must be timezone-aware')
    return moment.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def parse_timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z', value):
        raise ProtocolError('invalid timestamp')
    try:
        return datetime.strptime(value, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise ProtocolError('invalid timestamp') from exc


def validate_status(obj):
    if not isinstance(obj, dict):
        raise ProtocolError('status must be an object')
    keys = set(obj)
    if keys != STATUS_KEYS and keys != STATUS_KEYS | {'error_code'}:
        raise ProtocolError('status keys mismatch')
    if not is_operation_id(obj['operation_id']):
        raise ProtocolError('invalid operation_id')
    if obj['phase'] not in PHASES:
        raise ProtocolError('invalid phase')
    started = parse_timestamp(obj['started_at'])
    updated = parse_timestamp(obj['updated_at'])
    if updated < started:
        raise ProtocolError('updated_at before started_at')
    if 'error_code' in obj:
        if obj['phase'] not in ERROR_PHASES or not is_error_code(obj['error_code']):
            raise ProtocolError('invalid error_code')
    return dict(obj)


def build_status(operation_id, phase, started_at, updated_at, error_code=None):
    obj = {
        'operation_id': operation_id,
        'phase': phase,
        'started_at': format_timestamp(started_at),
        'updated_at': format_timestamp(updated_at),
    }
    if error_code is not None:
        obj['error_code'] = error_code
    return _dumps(validate_status(obj))


def parse_status(data):
    return validate_status(_loads_object(data, MAX_STATE_FILE_BYTES))


def validate_target(obj):
    if not isinstance(obj, dict) or set(obj) != TARGET_KEYS:
        raise ProtocolError('target keys mismatch')
    if not is_operation_id(obj['operation_id']) or not is_commit(obj['commit']):
        raise ProtocolError('invalid target')
    return dict(obj)


def build_target(operation_id, commit):
    return _dumps(validate_target({'operation_id': operation_id, 'commit': commit}))


def parse_target(data):
    return validate_target(_loads_object(data, MAX_STATE_FILE_BYTES))


def status_url(operation_id):
    if not is_operation_id(operation_id):
        raise ProtocolError('invalid operation_id')
    return f'{STATUS_URL_PATH}?operation={operation_id}'


def read_state_file(state_dir, name):
    """
    Read a small regular file from the state directory without following a
    symlink at the final component. Return ``None`` if it does not exist.
    """
    if name not in (STATUS_FILE, TARGET_FILE):
        raise ProtocolError('unsupported state file')
    path = os.path.join(state_dir, name)
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ProtocolError('state file unreadable') from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ProtocolError('state file is not a regular file')
        with os.fdopen(fd, 'rb') as handle:
            fd = None
            data = handle.read(MAX_STATE_FILE_BYTES + 1)
    finally:
        if fd is not None:
            os.close(fd)
    if len(data) > MAX_STATE_FILE_BYTES:
        raise ProtocolError('state file too large')
    return data


def read_status(state_dir):
    data = read_state_file(state_dir, STATUS_FILE)
    return None if data is None else parse_status(data)


def read_target(state_dir):
    data = read_state_file(state_dir, TARGET_FILE)
    return None if data is None else parse_target(data)
