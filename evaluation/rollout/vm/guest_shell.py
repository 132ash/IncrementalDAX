"""One non-interactive Bash per guest. This module is uploaded once at cold start.

Only the AgentENV HTTP proxy talks to the controller. Each RPC closes its own
connection so a VM snapshot never depends on a live host connection. The VM
preserves the listener, the subprocess, its open descriptors and background jobs.
"""
import base64
import fcntl
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import math
import os
import pty
import secrets
import selectors
import shlex
import signal
import subprocess
import sys
import termios
import time

MAX_REQUEST = 4 << 20
OUTPUT_LIMIT = 4096


class Capture:
    """Keep exact length and bounded first and last bytes, even without newlines."""
    def __init__(self):
        self.head = self.tail = b''
        self.length = 0

    def append(self, chunk):
        half = OUTPUT_LIMIT // 2
        self.length += len(chunk)
        take = half - len(self.head)
        self.head += chunk[:take]
        self.tail = (self.tail + chunk[take:])[-half:]

    def fields(self, name):
        data = self.head + self.tail
        return {name: data.decode('utf-8', 'replace'), name + '_bytes': self.length,
                name + '_truncated': self.length > OUTPUT_LIMIT}


def shell_cpu(pid):
    # /proc/<pid>/stat includes CPU of reaped foreground tasks. Detached workers
    # are accounted for by the VM/cgroup monitor, not charged to the next tool.
    with open('/proc/%s/stat' % pid) as stream:
        values = stream.read().rsplit(')', 1)[1].split()
    return sum(map(int, values[11:15])) / os.sysconf('SC_CLK_TCK')


class PersistentBash:
    def __init__(self, cwd, env):
        self.control, writer = os.pipe()
        # Keep low-numbered descriptors free for commands such as exec 8<file.
        result = fcntl.fcntl(writer, fcntl.F_DUPFD_CLOEXEC, 254)
        os.close(writer)
        self.pty, slave = pty.openpty()

        def session():
            os.setsid()
            fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
            os.close(slave)

        # Job control isolates the active foreground process group from services
        # deliberately started in the background. Command stdin is always /dev/null.
        self.result = result
        try:
            self.process = subprocess.Popen(
                ['/bin/bash', '--noprofile', '--norc', '-m', '-o', 'pipefail'],
                stdin=subprocess.PIPE, stdout=slave, stderr=slave, cwd=cwd, env=env,
                pass_fds=(result, slave), preexec_fn=session)
        except BaseException:
            os.close(self.pty)
            os.close(self.control)
            raise
        finally:
            os.close(slave)
            os.close(result)
        os.set_blocking(self.pty, False)
        self.broken = False
        self.process.stdin.write(b'umask 022\n')
        self.process.stdin.flush()

    def check(self):
        if self.broken:
            raise RuntimeError('shell_exited:already_broken')
        if self.process.poll() is not None:
            self._fail('process')
        return {'shell_pid': self.process.pid, 'uid': os.getuid()}

    def _fail(self, reason):
        # EOF or PTY hangup can precede waitpid reporting the exit. Only wait
        # on the failure path. Neither the command nor its output leaves here.
        try:
            code = self.process.wait(timeout=.05)
        except subprocess.TimeoutExpired:
            status = ''
        else:
            status = f':exit_code={code}' if code >= 0 else f':signal={-code}'
        raise RuntimeError(f'shell_exited:{reason}{status}') from None

    def _read(self, stream, fd, size):
        try:
            data = os.read(fd, size)
        except OSError as exc:
            self._fail(f'{stream}:read_errno={exc.errno}')
        if not data:
            self._fail(f'{stream}:eof')
        return data

    def close(self):
        if self.process.stdin.closed:
            return
        self.broken = True
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait()
        self.process.stdin.close()
        os.close(self.pty)
        os.close(self.control)

    def cancel(self):
        # A timed out shell command may contain a list of further writes. Never
        # continue evaluating the tail of that list or submit another command.
        try:
            foreground = os.tcgetpgrp(self.pty)
            os.kill(self.process.pid, signal.SIGSTOP)
            if foreground > 0 and foreground != self.process.pid:
                os.killpg(foreground, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.close()

    def run(self, command, timeout):
        if not isinstance(command, str) or '\x00' in command:
            raise ValueError('expected NUL-free command')
        if not math.isfinite(timeout) or not 0 < timeout <= 14400:
            raise ValueError('invalid timeout')
        self.check()
        # A fresh pipe pair avoids leaking late background output into another
        # command. Services should redirect their output to their own files.
        pairs = {}
        try:
            for key in ('stdout', 'stderr'):
                pairs[key] = os.pipe()
            return self._execute(command, timeout, pairs)
        except BaseException:
            self.broken = True
            raise
        finally:
            for pair in pairs.values():
                for fd in pair:
                    os.close(fd)

    def _execute(self, command, timeout, pairs):
        captures = {k: Capture() for k in pairs}
        nonce = secrets.token_hex(16)
        path = '/proc/%d/fd/' % os.getpid()
        script = (
            'builtin eval -- ' + shlex.quote(command) + ' </dev/null ' + str(self.result) + '>&-'
            + ' >' + path + str(pairs['stdout'][1]) + ' 2>' + path + str(pairs['stderr'][1])
            + '\nbuiltin printf "' + nonce + ' %s\\n" "$?" >&' + str(self.result) + '\n')
        status = b''
        code, timed_out = None, False
        with selectors.DefaultSelector() as poll:
            for name, (reader, _) in pairs.items():
                os.set_blocking(reader, False)
                poll.register(reader, selectors.EVENT_READ, name)
            poll.register(self.control, selectors.EVENT_READ, 'control')
            poll.register(self.pty, selectors.EVENT_READ, 'pty')
            cpu = shell_cpu(self.process.pid)
            start = time.monotonic_ns()
            try:
                self.process.stdin.write(script.encode('utf-8'))
                self.process.stdin.flush()
            except OSError as exc:
                self._fail(f'stdin:write_errno={exc.errno}')
            while code is None:
                remaining = timeout - (time.monotonic_ns() - start) / 1e9
                if remaining <= 0:
                    timed_out = True
                    self.cancel()
                    code = 124
                    break
                for key, _ in poll.select(min(remaining, 1.0)):
                    if self.process.poll() is not None:
                        self._fail('process')
                    data = self._read(key.data, key.fd, 65536)
                    if key.data == 'control':
                        status += data
                        if len(status) > 40:
                            self._fail('control:oversize_record')
                        if status.endswith(b'\n'):
                            token, separator, value = status.rstrip(b'\n').partition(b' ')
                            if not separator or token != nonce.encode() or not value.isdigit():
                                self._fail('control:invalid_record')
                            code = int(value)
                    elif key.data in captures:
                        captures[key.data].append(data)
            elapsed = time.monotonic_ns() - start
            # A control record can arrive before previously written data on
            # either pipe. Drain only the backlog present at foreground exit.
            for name, (fd, _) in pairs.items():
                try:
                    pending = int.from_bytes(fcntl.ioctl(fd, termios.FIONREAD, b'\0'*4), sys.byteorder)
                except OSError as exc:
                    self._fail(f'{name}:drain_errno={exc.errno}')
                while pending:
                    data = self._read(name, fd, min(65536, pending))
                    captures[name].append(data)
                    pending -= len(data)
        result = dict(exit_code=code, tool_wall_ns=elapsed, timed_out=timed_out,
                      signal=signal.SIGKILL if timed_out else None,
                      guest_tool_cpu_s=None if timed_out else shell_cpu(self.process.pid) - cpu)
        for name, stream in captures.items():
            result.update(stream.fields(name))
        return result


class Control(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        size = int(self.headers.get('Content-Length', -1))
        if (self.path != '/bash' or not 0 < size <= MAX_REQUEST or
                not hmac.compare_digest(self.headers.get('X-ASB-Token', ''), self.server.token)):
            self.send_error(403)
            return
        payload = json.loads(self.rfile.read(size))
        # AgentENV applies a response-header deadline. Send headers before the
        # command starts, then one bounded JSON record when it is complete.
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Connection', 'close')
        self.end_headers()
        try:
            shell = self.server.shell
            if payload == {'ping': True}:
                response = shell.check()
            else:
                response = shell.run(payload['command'], payload['timeout'])
        except Exception as exc:
            response = {'error': str(exc)}
        self.wfile.write(json.dumps(response).encode() + b'\n')


def launch(options):
    if os.getuid() != options['uid']:
        raise RuntimeError('unexpected guest uid')
    environment = dict(PATH=os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin'),
                       HOME=os.environ.get('HOME', '/root'), LANG='C.UTF-8', LC_ALL='C.UTF-8',
                       TZ='UTC', TERM='dumb')
    environment.update(options['env'])
    server = HTTPServer(('0.0.0.0', 0), Control)
    server.token = secrets.token_urlsafe(32)
    if os.fork():
        print(json.dumps(dict(token=server.token, port=server.server_port)))
        return
    os.setsid()
    with open('/dev/null', 'r+b') as devnull:
        for fd in (0, 1, 2):
            os.dup2(devnull.fileno(), fd)
    server.shell = PersistentBash(options['cwd'], environment)
    try:
        server.serve_forever()
    finally:
        server.shell.close()


if __name__ == '__main__':
    launch(json.loads(base64.b64decode(sys.argv[1])))
