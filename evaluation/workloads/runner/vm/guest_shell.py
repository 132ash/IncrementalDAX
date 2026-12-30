"""One non-interactive Bash per guest. This module is uploaded once at cold start.

Only the AgentENV HTTP proxy talks to the controller. Each RPC closes its own
connection so a VM snapshot never depends on a live host connection. The VM
preserves the listener, the subprocess, its open descriptors and background jobs.
"""
import base64
import fcntl
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import math
import os
import pty
import re
import secrets
import selectors
import shlex
import signal
import socketserver
import stat
import subprocess
import sys
import termios
import time

MAX_REQUEST = 4 << 20
OUTPUT_LIMIT = 4096

# This is a shell lifetime policy for open-ended tools, not a security filter.
# Match explicit simple commands, including "cmd || exit" and "set -euo pipefail".
# Leave plain redirections such as "exec 8<file" in the persistent shell.
_ENDS_SESSION = re.compile(
    r'(?m)(?:^|[;&|]|\b(?:then|else|do)\s+|\{[ \t]+)[ \t]*(?:(?:builtin|command)\s+)?'
    r'(?:exit(?=$|[\s;&|<>])|exec[ \t]+(?![ \t]|\d*[<>])'
    r'|set[ \t]+(?:(?:-o[ \t]+\w+|-[a-zA-Z]+)[ \t]+)*(?:-[a-zA-Z]*[eu]|-o[ \t]+(?:errexit|nounset)\b))'
)
# A common way to write smoke.sh. Its shebang and strict mode are file data.
_LITERAL_SCRIPT = re.compile(r"""(?m)(?<!<)<<[ \t]*(['"])(\w+)\1[ \t]*\n[\s\S]*?^\2$""")


def needs_subshell(command):
    # Match the dispatch policy on a copy. Only the unmodified command is run.
    return bool(_ENDS_SESSION.search(_LITERAL_SCRIPT.sub('', command)))


def initial_diagnostics():
    return dict(stage='precheck', command_started=False, errexit=None, nounset=None,
                pipefail=None, shell_exit_code=None, shell_signal=None,
                channel=None, fault=None, errno=None)


class SessionFailure(RuntimeError):
    def __init__(self, detail, diagnostics):
        super().__init__(detail)
        self.shell_diagnostics = diagnostics


class Capture:
    """Keep exact length and bounded first and last bytes, even without newlines."""
    def __init__(self, limit=OUTPUT_LIMIT, *, digest=False):
        self.limit = limit
        self.digest = hashlib.sha256() if digest else None
        self.head = self.tail = b''
        self.length = 0

    def append(self, chunk):
        if self.digest is not None:
            self.digest.update(chunk)
        half = self.limit // 2
        self.length += len(chunk)
        take = half - len(self.head)
        self.head += chunk[:take]
        self.tail = (self.tail + chunk[take:])[-(self.limit - half):]

    def fields(self, name):
        data = self.head + self.tail
        fields = {name: data.decode('utf-8', 'replace'), name + '_bytes': self.length,
                  name + '_truncated': self.length > self.limit}
        if self.digest is not None and (self.length > self.limit or '\ufffd' in fields[name]):
            fields[name + '_sha256'] = self.digest.hexdigest()
        return fields


def c4_scripts(root='/app'):
    """Observe file metadata only. No checker or code runs at a cut."""
    mask = 0
    for bit, name in enumerate(('compress.py', 'decompress.py')):
        try:
            info = os.lstat(os.path.join(root, name))
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode) and info.st_size > 0:
            mask |= 1 << bit
    return mask


def shell_cpu(pid):
    # /proc/<pid>/stat includes CPU of reaped foreground tasks. Detached workers
    # are accounted for by the VM/cgroup monitor, not charged to the next tool.
    with open('/proc/%s/stat' % pid) as stream:
        values = stream.read().rsplit(')', 1)[1].split()
    return sum(map(int, values[11:15])) / os.sysconf('SC_CLK_TCK')


def has_children(pid):
    try:
        with open('/proc/%d/task/%d/children' % (pid, pid)) as children:
            return bool(children.read().strip())
    except FileNotFoundError:
        # Some guest kernels omit CONFIG_PROC_CHILDREN.
        for entry in os.listdir('/proc'):
            if entry.isdigit():
                try:
                    with open('/proc/%s/stat' % entry) as f:
                        if int(f.read().rsplit(')', 1)[1].split()[1]) == pid:
                            return True
                except FileNotFoundError:
                    continue
        return False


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
        self.diagnostics = initial_diagnostics()
        self.process.stdin.write(b'umask 022\n')
        self.process.stdin.flush()

    def check(self):
        self.diagnostics = initial_diagnostics()
        if self.broken:
            self.diagnostics.update(channel='process', fault='already_broken')
            raise SessionFailure('shell_exited:already_broken', self.diagnostics)
        if self.process.poll() is not None:
            self._fail('process')
        return {'shell_pid': self.process.pid, 'uid': os.getuid()}

    def _fail(self, reason):
        # EOF or PTY hangup can precede waitpid reporting the exit. Only wait
        # on the failure path. Neither the command nor its output leaves here.
        channel, _, fault = reason.partition(':')
        fault, _, number = fault.partition('=')
        self.diagnostics.update(channel=channel, fault=fault or 'exit',
                                errno=int(number) if number else None)
        try:
            code = self.process.wait(timeout=.05)
        except subprocess.TimeoutExpired:
            status = ''
        else:
            status = f':exit_code={code}' if code >= 0 else f':signal={-code}'
            self.diagnostics['shell_exit_code' if code >= 0 else 'shell_signal'] = abs(code)
        raise SessionFailure(f'shell_exited:{reason}{status}', self.diagnostics) from None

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

    def run(self, command, timeout, output_limit=OUTPUT_LIMIT, *, guard=False, digest=False):
        if type(output_limit) is not int or output_limit <= 0:
            raise ValueError('invalid output limit')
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
            return self._execute(command, timeout, pairs, output_limit, guard, digest)
        except BaseException:
            self.broken = True
            raise
        finally:
            for pair in pairs.values():
                for fd in pair:
                    os.close(fd)

    def _execute(self, command, timeout, pairs, output_limit, guard, digest=False):
        captures = {k: Capture(output_limit, digest=digest) for k in pairs}
        nonce = secrets.token_hex(16)
        path = '/proc/%d/fd/' % os.getpid()
        # The preceding umask or status printf has already set $? and PIPESTATUS
        # to zero. Preserve $_ with the unused final argument and keep eval on
        # the same line. Never put eval in a conditional that disables errexit.
        # This marker attests entry to the command boundary, not which statements
        # ran or why Bash terminated. No command text enters the control pipe.
        invoke = 'builtin eval -- ' + shlex.quote(command)
        isolated = guard and needs_subshell(command)
        if isolated:
            # Preserve real short-circuiting and the exit status. The command is
            # interpreted once and gets the same open files, directory and variables.
            invoke = '( ' + invoke + ' )'
        script = (
            'builtin printf "' + nonce + ' start %s%.0s\\n" "$SHELLOPTS" "${_-}" >&' + str(self.result)
            + '; ' + invoke + ' </dev/null ' + str(self.result) + '>&-'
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
            self.diagnostics.update(stage='dispatch', command_started=None)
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
                    self.diagnostics.update(channel='process', fault='timeout')
                    rc = self.process.returncode
                    self.diagnostics['shell_exit_code' if rc >= 0 else 'shell_signal'] = abs(rc)
                    code = 124
                    break
                # Bash can exit before the first wakeup. Consume its queued
                # marker before interpreting a simultaneous PTY hangup.
                events = poll.select(min(remaining, 1.0))
                for key, _ in sorted(events, key=lambda event: event[0].data != 'control'):
                    if key.data != 'control' and self.process.poll() is not None:
                        self._fail('process')
                    data = self._read(key.data, key.fd, 65536)
                    if key.data == 'control':
                        status += data
                        if not self.diagnostics['command_started']:
                            marker, newline, rest = status.partition(b'\n')
                            if len(marker) > 512:
                                self._fail('control:oversize_record')
                            if not newline:
                                continue
                            prefix = nonce.encode() + b' start '
                            if not marker.startswith(prefix):
                                self._fail('control:invalid_record')
                            options = marker[len(prefix):].split(b':')
                            self.diagnostics.update(stage='executing', command_started=True,
                                                    errexit=b'errexit' in options,
                                                    nounset=b'nounset' in options,
                                                    pipefail=b'pipefail' in options)
                            status = rest
                        if len(status) > 40:
                            self._fail('control:oversize_record')
                        if status.endswith(b'\n'):
                            token, separator, value = status.rstrip(b'\n').partition(b' ')
                            if not separator or token != nonce.encode() or not value.isdigit():
                                self._fail('control:invalid_record')
                            code = int(value)
                            self.diagnostics['stage'] = 'drain'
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
        if not timed_out:
            self.diagnostics['stage'] = 'complete'
        result = dict(exit_code=code, tool_wall_ns=elapsed, timed_out=timed_out,
                      shell_diagnostics=self.diagnostics,
                      signal=signal.SIGKILL if timed_out else None,
                      guest_tool_cpu_s=None if timed_out else shell_cpu(self.process.pid) - cpu)
        if guard:
            result['subshell'] = isolated
        # Observe the persistent shell without injecting a probe into its
        # history or reading task data. Never include volatile guest PIDs.
        if not timed_out:
            pid = self.process.pid
            try:
                cwd = os.readlink('/proc/%d/cwd' % pid)
                if not has_children(pid):
                    state = [cwd, *[self.diagnostics[k] for k in ('errexit', 'nounset', 'pipefail')]]
                    result['shell_state_id'] = hashlib.sha256(json.dumps(state).encode()).hexdigest()
            except OSError:
                # Unobservable boundaries cannot supply a reusable prefix.
                pass
        for name, stream in captures.items():
            result.update(stream.fields(name))
        return result


class ControlServer(HTTPServer):
    """The proxy uses the numeric listener port. Never resolve the VM hostname."""

    def server_bind(self):
        # HTTPServer normally calls getfqdn(), which can wait for DNS even in
        # an offline sandbox. Keep TCPServer's bind and ephemeral-port handling.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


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
                if payload.get('c4_frontier'):
                    try:
                        cwd = os.readlink('/proc/%d/cwd' % shell.process.pid)
                    except OSError:
                        cwd = None
                    self.server.shards.before(payload['command'], cwd)
                response = shell.run(payload['command'], payload['timeout'], payload.get('output_limit', OUTPUT_LIMIT),
                                     guard=payload.get('guard', False), digest=payload.get('digest', False))
                if payload.get('c4_frontier'):
                    response['c4_frontier'] = self.server.shards.after(response)
                if payload.get('c4_scripts'):
                    response['c4_scripts'] = c4_scripts()
                if payload.get('root_space'):
                    fs = os.statvfs('/')
                    response['root_available_kib'] = fs.f_bavail * fs.f_frsize // 1024
        except Exception as exc:
            response = {'error': str(exc)}
            if isinstance(exc, SessionFailure):
                response['shell_diagnostics'] = exc.shell_diagnostics
        self.wfile.write(json.dumps(response).encode() + b'\n')


def launch(options):
    if os.getuid() != options['uid']:
        raise RuntimeError('unexpected guest uid')
    environment = dict(PATH=os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin'),
                       HOME=os.environ.get('HOME', '/root'), LANG='C.UTF-8', LC_ALL='C.UTF-8',
                       TZ='UTC', TERM='dumb')
    environment.update(options['env'])
    server = ControlServer(('0.0.0.0', 0), Control)
    server.token = secrets.token_urlsafe(32)
    if options.get('c4_frontier'):
        from c4_frontier import ShardProbe
        server.shards = ShardProbe(watch=options['c4_frontier'] == 'watch')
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
