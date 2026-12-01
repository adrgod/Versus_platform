"""
Hand a validated request to the NAS forced command over SSH.

Only ever runs ``ssh`` with a fixed argument array; the remote command is the
constant ``deployment.protocol.REMOTE_COMMAND`` and the request travels on
stdin. ssh stderr is discarded (it can contain host details) and never shown.
"""

import subprocess
from dataclasses import dataclass

from deployment import protocol

SSH_BINARY = 'ssh'
DISPATCH_TIMEOUT_SECONDS = 15
CONNECT_TIMEOUT_SECONDS = 8

ACCEPTED = 'accepted'
REJECTED = 'rejected'
UNKNOWN = 'unknown'  # may or may not have reached the host; never re-dispatch
FAILED = 'failed'  # definitely not dispatched (ssh could not start)


@dataclass(frozen=True)
class DispatchResult:
    outcome: str
    error_code: str = ''


def ssh_args(config):
    return [
        SSH_BINARY,
        '-F', '/dev/null',
        '-T',
        '-x',
        '-a',
        '-o', 'BatchMode=yes',
        '-o', 'StrictHostKeyChecking=yes',
        '-o', 'CheckHostIP=no',
        '-o', 'UpdateHostKeys=no',
        '-o', f'UserKnownHostsFile={config.known_hosts_file}',
        '-o', 'GlobalKnownHostsFile=/dev/null',
        '-o', 'IdentitiesOnly=yes',
        '-o', 'IdentityAgent=none',
        '-o', f'IdentityFile={config.key_file}',
        '-o', 'PasswordAuthentication=no',
        '-o', 'KbdInteractiveAuthentication=no',
        '-o', 'ForwardAgent=no',
        '-o', 'ForwardX11=no',
        '-o', 'ClearAllForwardings=yes',
        '-o', 'PermitLocalCommand=no',
        '-o', 'RequestTTY=no',
        '-o', f'ConnectTimeout={CONNECT_TIMEOUT_SECONDS}',
        '-o', 'ServerAliveInterval=5',
        '-o', 'ServerAliveCountMax=2',
        '-o', 'LogLevel=ERROR',
        '-p', str(config.ssh_port),
        '-l', config.ssh_user,
        '--',
        config.ssh_host,
        protocol.REMOTE_COMMAND,
    ]


def dispatch(config, operation_id, release_id, tag, commit, run=subprocess.run):
    if not config.ready:
        return DispatchResult(FAILED, 'not_configured')
    payload = protocol.build_request(operation_id, release_id, tag, commit)
    try:
        completed = run(
            ssh_args(config),
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=DISPATCH_TIMEOUT_SECONDS,
            shell=False,
            check=False,
            env={'PATH': '/usr/local/bin:/usr/bin:/bin', 'LC_ALL': 'C'},
        )
    except subprocess.TimeoutExpired:
        return DispatchResult(UNKNOWN, 'timeout')
    except OSError:
        return DispatchResult(FAILED, 'ssh_unavailable')
    stdout = completed.stdout or b''
    lines = [line for line in stdout[: protocol.MAX_ACK_BYTES * 4].splitlines() if line.strip()]
    if lines:
        try:
            accepted, code = protocol.parse_ack(lines[-1], operation_id)
        except protocol.ProtocolError:
            pass
        else:
            if accepted and completed.returncode == 0:
                return DispatchResult(ACCEPTED)
            if not accepted:
                return DispatchResult(REJECTED, code)
    return DispatchResult(UNKNOWN, 'no_ack')
