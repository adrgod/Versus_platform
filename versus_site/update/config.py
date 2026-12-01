"""
Validated update configuration.

Settings (all read from the environment in ``versus_site/settings.py``):

* ``VERSUS_UPDATE_ENABLED``           bool, default false.
* ``VERSUS_UPDATE_SSH_HOST``          NAS host name or IP literal.
* ``VERSUS_UPDATE_SSH_PORT``          int, default 22.
* ``VERSUS_UPDATE_SSH_USER``          dedicated restricted account.
* ``VERSUS_UPDATE_SSH_KEY_FILE``      absolute path, private key (mode 0600/0400).
* ``VERSUS_UPDATE_KNOWN_HOSTS_FILE``  absolute path, pinned NAS host key.
* ``VERSUS_UPDATE_GITHUB_TOKEN_FILE`` optional absolute path, read-only token.
* ``VERSUS_UPDATE_STATE_DIR``         read-only host state mount; empty disables.
* ``VERSUS_APP_COMMIT``               from ``APP_COMMIT``; commit of this image.

Values are checked here, never passed to a shell, and every path must be a
plain absolute path so it cannot smuggle extra ``ssh -o`` options.
"""

import os
import re
import stat
from dataclasses import dataclass

from django.conf import settings

from deployment import protocol

HOST_RE = re.compile(r'\A(?=.{1,253}\Z)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\Z')
USER_RE = re.compile(r'\A[a-z_][a-z0-9_-]{0,31}\Z')
PATH_RE = re.compile(r'\A/[A-Za-z0-9._/-]{1,255}\Z')
TOKEN_RE = re.compile(r'\A[A-Za-z0-9_]{20,255}\Z')


@dataclass(frozen=True)
class UpdateConfig:
    enabled: bool
    problems: tuple
    ssh_host: str = ''
    ssh_port: int = 22
    ssh_user: str = ''
    key_file: str = ''
    known_hosts_file: str = ''
    github_token_file: str = ''
    state_dir: str = ''

    @property
    def ready(self):
        return self.enabled and not self.problems


def _safe_path(value):
    return isinstance(value, str) and PATH_RE.match(value) is not None and '/../' not in value + '/' and '/./' not in value + '/'


def _regular_file(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st if stat.S_ISREG(st.st_mode) else None


def current_commit():
    value = getattr(settings, 'VERSUS_APP_COMMIT', '') or ''
    value = value.strip().lower()
    return value if protocol.is_commit(value) else ''


def load_config():
    enabled = bool(getattr(settings, 'VERSUS_UPDATE_ENABLED', False))
    host = getattr(settings, 'VERSUS_UPDATE_SSH_HOST', '') or ''
    port = getattr(settings, 'VERSUS_UPDATE_SSH_PORT', 22)
    user = getattr(settings, 'VERSUS_UPDATE_SSH_USER', '') or ''
    key = getattr(settings, 'VERSUS_UPDATE_SSH_KEY_FILE', '') or ''
    known = getattr(settings, 'VERSUS_UPDATE_KNOWN_HOSTS_FILE', '') or ''
    token = getattr(settings, 'VERSUS_UPDATE_GITHUB_TOKEN_FILE', '') or ''
    state = getattr(settings, 'VERSUS_UPDATE_STATE_DIR', '') or ''
    if not enabled:
        return UpdateConfig(enabled=False, problems=('Updates are disabled (VERSUS_UPDATE_ENABLED is off).',))

    problems = []
    if not HOST_RE.match(host) or host.startswith('-'):
        problems.append('VERSUS_UPDATE_SSH_HOST is missing or not a plain host name/IP address.')
    if type(port) is not int or not 0 < port < 65536:
        problems.append('VERSUS_UPDATE_SSH_PORT must be between 1 and 65535.')
    if not USER_RE.match(user):
        problems.append('VERSUS_UPDATE_SSH_USER is missing or invalid.')
    if not _safe_path(key):
        problems.append('VERSUS_UPDATE_SSH_KEY_FILE must be an absolute plain path.')
    else:
        st = _regular_file(key)
        if st is None:
            problems.append('VERSUS_UPDATE_SSH_KEY_FILE is not a readable file.')
        elif st.st_mode & 0o077:
            problems.append('VERSUS_UPDATE_SSH_KEY_FILE must not be readable by group or others.')
        elif not os.access(key, os.R_OK):
            problems.append('VERSUS_UPDATE_SSH_KEY_FILE is not readable by the app user.')
    if not _safe_path(known):
        problems.append('VERSUS_UPDATE_KNOWN_HOSTS_FILE must be an absolute plain path.')
    else:
        st = _regular_file(known)
        if st is None or st.st_size == 0 or not os.access(known, os.R_OK):
            problems.append('VERSUS_UPDATE_KNOWN_HOSTS_FILE is missing or empty; pin the NAS host key first.')
    if token:
        if not _safe_path(token) or _regular_file(token) is None or not os.access(token, os.R_OK):
            problems.append('VERSUS_UPDATE_GITHUB_TOKEN_FILE is set but not a readable file.')
    if not _safe_path(state) or not os.path.isdir(state):
        problems.append('VERSUS_UPDATE_STATE_DIR is missing or not a directory.')
    return UpdateConfig(
        enabled=True,
        problems=tuple(problems),
        ssh_host=host,
        ssh_port=port if type(port) is int else 22,
        ssh_user=user,
        key_file=key,
        known_hosts_file=known,
        github_token_file=token,
        state_dir=state,
    )


def read_github_token(config):
    """Return the token or '' if none is configured. Raises ValueError if malformed."""
    if not config.github_token_file:
        return ''
    with open(config.github_token_file, 'r', encoding='ascii', errors='strict') as handle:
        value = handle.read(512).strip()
    if not TOKEN_RE.match(value):
        raise ValueError('GitHub token file content is malformed')
    return value
