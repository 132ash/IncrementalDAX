"""AgentENV loopback client for network isolation and persistent Bash."""
import asyncio
import base64
from dataclasses import dataclass, field
import http.client
import json
from pathlib import Path
import re
import time
import socket
from urllib.parse import urlsplit

from .guest_shell import MAX_REQUEST, OUTPUT_LIMIT, initial_diagnostics

_SHELL_LIMITS = """
import os, resource, sys
value = int(sys.argv[1])
for label in (resource.RLIMIT_SIGPENDING, resource.RLIMIT_NPROC):
    _, hard = resource.getrlimit(label)
    if hard != resource.RLIM_INFINITY:
        hard = max(hard, value)
    resource.setrlimit(label, (value, hard))
    if resource.getrlimit(label)[0] != value:
        raise RuntimeError('guest process limits did not take effect')
os.execv(sys.executable, [sys.executable, *sys.argv[2:]])
"""


def _diagnostics(value):
    """A guest can only report bounded counters, flags and known diagnostic labels."""
    if not isinstance(value, dict) or value.keys() != initial_diagnostics().keys():
        return None
    if (value['stage'] not in ('precheck', 'dispatch', 'executing', 'drain', 'complete')
            or value['channel'] not in (None, 'process', 'stdin', 'control', 'pty', 'stdout', 'stderr')
            or value['fault'] not in (None, 'exit', 'already_broken', 'timeout', 'eof', 'write_errno',
                                      'read_errno', 'drain_errno', 'oversize_record', 'invalid_record')):
        return None
    for field in ('command_started', 'errexit', 'nounset', 'pipefail'):
        if value[field] is not None and type(value[field]) is not bool:
            return None
    for field, maximum in (('shell_exit_code', 255), ('shell_signal', 64), ('errno', 4095)):
        number = value[field]
        if number is not None and not (type(number) is int and 0 <= number <= maximum):
            return None
    return value


class ShellExited(RuntimeError):
    """The controller lost its persistent session. The tool may have written data."""

    def __init__(self, detail, shell_diagnostics=None):
        # Only controller diagnostics belong in the result and stderr. A guest
        # response must not be able to append a command or its output here.
        if not re.fullmatch(
            r'shell_exited:(?:already_broken|process|stdin:write_errno=\d{1,4}|'
            r'control:(?:oversize_record|invalid_record)|'
            r'(?:control|pty|stdout|stderr):(?:eof|(?:read|drain)_errno=\d{1,4}))'
            r'(?::(?:signal|exit_code)=\d{1,3})?', detail, re.ASCII
        ):
            detail = 'shell_exited'
        super().__init__(detail)
        self.shell_diagnostics = _diagnostics(shell_diagnostics)


def _service_port(url):
    address = urlsplit(url)
    if address.scheme != 'http' or address.hostname != '127.0.0.1' or not address.port:
        raise ValueError('expected an owned local AgentENV service')
    return address.port


def offline(session, sid):
    """Apply AgentENV's outbound policy before bootstrap or replayed commands."""
    connection = http.client.HTTPConnection('127.0.0.1', _service_port(session.url), timeout=10)
    headers = {"X-API-Key": session.env["AENV_API_KEY"], "Content-Type": "application/json"}
    path = "/sandboxes/" + sid
    try:
        connection.request("PUT", path + "/network", b'{"allow_internet_access":false}', headers)
        response = connection.getresponse()
        response.read()
        if response.status != 204:
            raise RuntimeError(f"AgentENV rejected offline policy ({response.status})")
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        detail = json.loads(response.read())
        if response.status != 200 or detail.get("allowInternetAccess") is not False:
            raise RuntimeError("AgentENV did not confirm offline policy")
    finally:
        connection.close()


@dataclass(frozen=True)
class Endpoint:
    port: int
    token: str = field(repr=False)
    shell_pid: int = 0


@dataclass
class _Request:
    phase: str = 'queued'
    sock: socket.socket | None = None
    cancelled: bool = False


class ShellTransport:
    """No implicit retries after a command has possibly started."""

    def __init__(self, url):
        self.port = _service_port(url)
        self.endpoints = {}
        self.snapshots = {}
        self.locks = {}
        self._active = {}

    @property
    def active_phases(self):
        return {sid: request.phase for sid, request in self._active.items()}

    @property
    def connections(self):
        return {sid: request.sock for sid, request in self._active.items() if request.sock}

    async def _call(self, sid, endpoint, payload, timeout):
        # A cancelled asyncio task can outlive its worker or vice versa. Keep
        # worker updates scoped to this request even after the owner retires it.
        request = self._active[sid] = _Request()
        try:
            return await asyncio.to_thread(self._rpc, sid, endpoint, payload, timeout, request)
        except BaseException as exc:
            exc.rpc_phase = request.phase
            request.cancelled = True
            if request.sock:
                try:
                    request.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            raise
        finally:
            self._active.pop(sid, None)

    def _rpc(self, sid, endpoint, payload, timeout, request):
        request.phase = 'encode'
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
        if len(body) > MAX_REQUEST:
            raise ValueError('guest request too large')
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=timeout)
        try:
            request.phase = 'connect'
            connection.connect()
            # Retain the socket for cancelling both sends and close-delimited
            # reads, when HTTPConnection relinquishes it to HTTPResponse.
            request.sock = connection.sock
            if request.cancelled:
                raise asyncio.CancelledError
            request.phase = 'send_request'
            connection.request('POST', '/proxy/bash', body=body, headers={
                'Content-Type': 'application/json', 'Connection': 'close',
                'X-AgentEnv-Sandbox-Id': sid, 'X-AgentEnv-Target-Port': str(endpoint.port),
                'X-ASB-Token': endpoint.token})
            request.phase = 'response_headers'
            response = connection.getresponse()
            if response.status != 200:
                raise RuntimeError(f'guest transport HTTP {response.status}')
            request.phase = 'response_body'
            # Two streams, up to six JSON bytes per input byte plus diagnostics.
            capacity = max(128 << 10, 12 * payload.get('output_limit', OUTPUT_LIMIT) + 8192)
            raw = response.read(capacity + 1)
            if len(raw) > capacity:
                raise ValueError('guest response exceeds capture size')
            request.phase = 'decode'
            value = json.loads(raw)
            if 'error' in value:
                if value['error'].partition(':')[0] == 'shell_exited':
                    raise ShellExited(value['error'], value.get('shell_diagnostics'))
                raise RuntimeError(value['error'])
            if 'shell_diagnostics' in value:
                value['shell_diagnostics'] = _diagnostics(value['shell_diagnostics'])
            return value
        finally:
            connection.close()

    async def _join(self, sid, endpoint, uid):
        # Only the side-effect-free readiness check can be retried during boot.
        deadline = time.monotonic() + 15
        while True:
            try:
                state = await self._call(sid, endpoint, {'ping': True}, 3)
                break
            except (OSError, http.client.HTTPException, RuntimeError) as exc:
                if time.monotonic() >= deadline or isinstance(exc, ShellExited):
                    raise
                await asyncio.sleep(.05)
        if state['uid'] != uid or endpoint.shell_pid not in (0, state['shell_pid']):
            raise RuntimeError('restored Bash identity differs from snapshot')
        self.endpoints[sid] = Endpoint(endpoint.port, endpoint.token, state['shell_pid'])
        self.locks[sid] = asyncio.Lock()

    async def start(self, command, sid, workload):
        path = '/opt/asb-input/guest_shell.py'
        options = dict(cwd=workload.get('cwd', '/'), uid=workload.get('uid', 0),
                       env=workload.get('env', {}))
        started = time.monotonic_ns()
        await command('upload', sid, Path(__file__).with_name('guest_shell.py'), path)
        if workload.get('c4_frontier'):
            from evaluation.workloads.tasks.c4 import frontier
            await command('upload', sid, Path(frontier.__file__), '/opt/asb-input/c4_frontier.py')
            options['c4_frontier'] = workload['c4_frontier']
        uploaded = time.monotonic_ns()
        launch = ['python3']
        if 'shell_limit' in workload:
            # Set actual limits only in the guest controller and its children.
            # The captured ulimit output still has to match byte for byte.
            launch += ['-c', _SHELL_LIMITS, str(workload['shell_limit'])]
        raw = await command('exec', sid, '--', *launch, path,
                            base64.b64encode(json.dumps(options).encode()).decode())
        launched = time.monotonic_ns()
        await self._join(sid, Endpoint(**json.loads(raw['stdout'])), options['uid'])
        return dict(upload=uploaded - started, launch=launched - uploaded,
                    ready=time.monotonic_ns() - launched)

    def snapshot(self, sid, snapshot):
        self.snapshots[snapshot] = self.endpoints[sid]

    async def restore(self, snapshot, sid, workload):
        await self._join(sid, self.snapshots[snapshot], workload.get('uid', 0))

    def retire(self, sid):
        self.endpoints.pop(sid, None)
        self.locks.pop(sid, None)

    async def exec(self, sid, step):
        if sid not in self.endpoints:
            raise RuntimeError('Bash session missing or indeterminate')
        timeout = step.get('timeout', 1800)
        async with self.locks[sid]:
            started = time.monotonic_ns()
            try:
                payload = dict(command=step['command'], timeout=timeout,
                               output_limit=step.get('output_limit', OUTPUT_LIMIT))
                for option in ('guard', 'digest', 'c4_scripts', 'c4_frontier', 'root_space'):
                    if step.get(option):
                        payload[option] = True
                result = await self._call(sid, self.endpoints[sid], payload, timeout + 10)
                if step.get('guard') and type(result.get('subshell')) is not bool:
                    raise RuntimeError('missing shell execution mode')
            except BaseException:
                self.retire(sid)
                raise
            result['rpc_ns'] = time.monotonic_ns() - started
            if result['timed_out']:
                self.retire(sid)
            return result
