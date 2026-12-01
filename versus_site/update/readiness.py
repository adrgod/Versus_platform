"""
Readiness of this app version for a host-driven update.

Shared by ``manage.py update_readiness`` (host, inside the candidate container)
and the public ``/_update/ready`` probe. Neither takes the admission gate: the
candidate is checked while the host still holds maintenance.
"""

import os

from django.conf import settings
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from deployment import protocol

from .config import current_commit

CSS_PATH = ('library', 'library.css')


class NotReady(Exception):
    """``code`` is a short sanitized reason; never a path or exception text."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def check(operation_id, commit=None):
    """Return this image's commit if ready for ``operation_id``; raise NotReady."""
    if not protocol.is_operation_id(operation_id) or (commit is not None and not protocol.is_commit(commit)):
        raise NotReady('invalid_arguments')
    own = current_commit()
    if not own:
        raise NotReady('commit_unknown')
    if commit is not None and commit != own:
        raise NotReady('commit_mismatch')
    state_dir = getattr(settings, 'VERSUS_UPDATE_STATE_DIR', '') or ''
    if not state_dir:
        raise NotReady('state_unavailable')
    try:
        target = protocol.read_target(state_dir)
    except protocol.ProtocolError:
        raise NotReady('target_invalid') from None
    if target is None or target['operation_id'] != operation_id or target['commit'] != own:
        raise NotReady('target_mismatch')
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
            if cursor.fetchone() != (1,):
                raise NotReady('database_unavailable')
        executor = MigrationExecutor(connection)
        pending = executor.migration_plan(executor.loader.graph.leaf_nodes())
    except NotReady:
        raise
    except Exception:
        raise NotReady('database_unavailable') from None
    if pending:
        raise NotReady('migrations_pending')
    if not os.path.isfile(os.path.join(str(settings.STATIC_ROOT), *CSS_PATH)):
        raise NotReady('static_missing')
    return own


def check_public(operation_id):
    """Probe for browsers: also require the host to report ``complete``."""
    if not protocol.is_operation_id(operation_id):
        raise NotReady('invalid_arguments')
    state_dir = getattr(settings, 'VERSUS_UPDATE_STATE_DIR', '') or ''
    if not state_dir:
        raise NotReady('state_unavailable')
    try:
        status = protocol.read_status(state_dir)
    except protocol.ProtocolError:
        raise NotReady('status_invalid') from None
    if status is None or status['operation_id'] != operation_id or status['phase'] != 'complete':
        raise NotReady('not_complete')
    check(operation_id)
