"""
Write admission gate shared with the NAS host helper.

The host owns ``admission.lock`` in ``VERSUS_UPDATE_STATE_DIR`` (read-only for
the app). To quiesce it first creates the ``maintenance`` flag, then takes
``LOCK_EX`` on the lock file and waits (bounded) for in-flight work to drain.

Every admission here opens its own descriptor, takes ``LOCK_SH`` without
blocking for long, and only then checks the flag. That order is race-free:

* flag already present  -> rejected after acquisition;
* flag created later     -> the host's ``LOCK_EX`` waits for our ``LOCK_SH``.

flock locks belong to the open file description, so nested admissions in one
process (a request that starts a background job) are separate shared locks
and never conflict with each other.

With no state directory configured there is no gate. With one configured, a
missing or unusable lock file fails closed.
"""

import fcntl
import os
import stat
import time
from contextlib import contextmanager

from django.conf import settings

from deployment import protocol

# Bounded wait for the shared lock; the host holds LOCK_EX for a whole update,
# so waiting longer would only stall the request.
ACQUIRE_TIMEOUT = 0.2
ACQUIRE_INTERVAL = 0.02


class UpdateInProgress(Exception):
    """Writes are refused: an update is running or the gate is unusable."""

    def __init__(self, message='An application update is in progress; try again after it finishes.'):
        super().__init__(message)


def state_dir():
    return getattr(settings, 'VERSUS_UPDATE_STATE_DIR', '') or ''


def acquire():
    """
    Return a descriptor holding ``LOCK_SH`` (or ``None`` when ungated).
    Raise UpdateInProgress when maintenance is active or the lock is unusable.
    The caller must ``release()`` it.
    """
    directory = state_dir()
    if not directory:
        return None
    path = os.path.join(directory, protocol.ADMISSION_LOCK_FILE)
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise UpdateInProgress('The update gate is unavailable; writes are refused.') from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise UpdateInProgress('The update gate is unavailable; writes are refused.')
        deadline = time.monotonic() + ACQUIRE_TIMEOUT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise UpdateInProgress() from None
                time.sleep(ACQUIRE_INTERVAL)
            except OSError as exc:
                raise UpdateInProgress('The update gate is unavailable; writes are refused.') from exc
        # Checked only after the lock is held; see the module docstring.
        if os.path.lexists(os.path.join(directory, protocol.MAINTENANCE_FILE)):
            raise UpdateInProgress()
    except BaseException:
        os.close(fd)
        raise
    return fd


def release(fd):
    if fd is not None:
        os.close(fd)  # closing the description drops the flock


@contextmanager
def hold():
    fd = acquire()
    try:
        yield
    finally:
        release(fd)
