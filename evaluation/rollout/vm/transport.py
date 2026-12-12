"""AgentENV loopback client for network isolation and persistent Bash."""
import asyncio
import base64
from dataclasses import dataclass, field
import http.client
import json
from pathlib import Path
import time
import socket
from urllib.parse import urlsplit

from .guest_shell import MAX_REQUEST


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


class ShellTransport:
    """No implicit retries after a command has possibly started."""

    def __init__(self, url):
        self.port = _service_port(url)
        self.endpoints = {}
        self.snapshots = {}
        self.locks = {}
        self.connections = {}

    def _rpc(self, sid, endpoint, payload, timeout):
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
        if len(body) > MAX_REQUEST:
            raise ValueError('guest request too large')
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=timeout)
        try:
            connection.request('POST', '/proxy/bash', body=body, headers={
                'Content-Type': 'application/json', 'Connection': 'close',
                'X-AgentEnv-Sandbox-Id': sid, 'X-AgentEnv-Target-Port': str(endpoint.port),
                'X-ASB-Token': endpoint.token})
            # HTTPConnection relinquishes its socket to HTTPResponse on a
            # close-delimited reply. Retain it to interrupt a cancelled read.
            self.connections[sid] = connection.sock
            response = connection.getresponse()
            if response.status != 200:
                raise RuntimeError(f'guest transport HTTP {response.status}')
            value = json.loads(response.read(128 << 10))
            if 'error' in value:
                raise RuntimeError(value['error'])
            return value
        finally:
            self.connections.pop(sid, None)
            connection.close()

    async def _join(self, sid, endpoint, uid):
        # Only the side-effect-free readiness check can be retried during boot.
        deadline = time.monotonic() + 15
        while True:
            try:
                state = await asyncio.to_thread(self._rpc, sid, endpoint, {'ping': True}, 3)
                break
            except (OSError, http.client.HTTPException, RuntimeError) as exc:
                if time.monotonic() >= deadline or 'shell_exited' in str(exc):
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
        await command('upload', sid, Path(__file__).with_name('guest_shell.py'), path)
        raw = await command('exec', sid, '--', 'python3', path,
                            base64.b64encode(json.dumps(options).encode()).decode())
        await self._join(sid, Endpoint(**json.loads(raw['stdout'])), options['uid'])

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
                result = await asyncio.to_thread(
                    self._rpc, sid, self.endpoints[sid],
                    dict(command=step['command'], timeout=timeout), timeout + 10)
            except BaseException:
                active = self.connections.pop(sid, None)
                if active:
                    try:
                        active.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                self.retire(sid)
                raise
            result['rpc_ns'] = time.monotonic_ns() - started
            if result['timed_out']:
                self.retire(sid)
            return result
