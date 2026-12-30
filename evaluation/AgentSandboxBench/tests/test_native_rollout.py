"""No network or privileged service. Tests use an actual non-interactive Bash."""
import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from evaluation_runtime import ServiceSession
from evaluation.workloads.runner.backends import MAIN_BACKENDS, UPSTREAM, get_profile
from evaluation.workloads.runner.events import feedback, observation
from evaluation.workloads.runner.vm.guest_shell import Control, ControlServer, PersistentBash, initial_diagnostics
from evaluation.workloads.runner.vm.transport import Endpoint, ShellExited, ShellTransport, offline
from evaluation.workloads.runner.runtime import AgentEnvRuntime, service_environment, validate_profile
from prepared_image_cache import cache_key


def test_offline_control_listener_avoids_hostname_resolution():
    with patch('socket.getfqdn', side_effect=AssertionError('unexpected guest DNS lookup')):
        with ControlServer(('127.0.0.1', 0), Control) as server:
            assert server.server_port == server.socket.getsockname()[1] > 0
            assert server.server_name == '127.0.0.1'


class ShellTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.shell = PersistentBash(tmp.name, dict(PATH='/usr/bin:/bin', LC_ALL='C.UTF-8'))
        self.addCleanup(self.shell.close)

    def test_controller_and_network_policy_reject_nonlocal_urls_before_connect(self):
        for url in ('http://example.invalid:8000', 'https://127.0.0.1:8000', 'http://127.0.0.1'):
            with self.subTest(url=url), patch('http.client.HTTPConnection') as connect:
                with self.assertRaises(ValueError):
                    ShellTransport(url)
                with self.assertRaises(ValueError):
                    offline(SimpleNamespace(url=url), 'unused')
                connect.assert_not_called()

    def test_command_bytes_state_and_private_control(self):
        result = self.shell.run("""mkdir state && cd state && value=preserved
cat > sample <<'END'
  "$variable"
trailing<space>
END
exec 8<sample
read -r first <&8 && printf 'exit_code=0' && printf err >&2 && false""".replace('<space>', ' '), 2)
        self.assertEqual((result['exit_code'], result['stdout'], result['stderr']), (1, 'exit_code=0', 'err'))
        follow = self.shell.run('IFS= read -r next <&8 && printf "%s|%s|%s" "$value" "$first" "$next"', 2)
        self.assertEqual(follow['stdout'], 'preserved|"$variable"|trailing ')

    def test_signal_during_command_is_distinct_from_preexisting_shell_loss(self):
        with self.assertRaisesRegex(RuntimeError, 'signal=9') as caught:
            self.shell.run('kill -KILL "$$"', 2)
        diagnostic = caught.exception.shell_diagnostics
        self.assertTrue(diagnostic['command_started'])
        self.assertEqual(diagnostic['shell_signal'], 9)
        self.assertIsNone(diagnostic['shell_exit_code'])

    def test_full_digest_on_both_streams_in_guarded_session(self):
        result = self.shell.run(r"printf 'abcdef'; printf '\377' >&2; exit 9", 2,
                                output_limit=4, guard=True, digest=True)
        self.assertTrue(result['subshell'])
        self.assertEqual(result['exit_code'], 9)
        self.assertEqual(result['stdout'], 'abef')
        self.assertEqual(result['stdout_sha256'], sha256(b'abcdef').hexdigest())
        self.assertEqual(result['stderr_sha256'], sha256(b'\xff').hexdigest())
        follow = self.shell.run("printf ok", 2, digest=True)
        self.assertEqual(follow['stdout'], 'ok')
        self.assertNotIn('stdout_sha256', follow)

    def test_stream_truncation_and_foreground_timeout(self):
        result = self.shell.run("printf start; head -c 200000 /dev/zero; printf end; head -c 9000 /dev/zero >&2", 2)
        self.assertEqual((result['stdout_bytes'], result['stderr_bytes']), (200008, 9000))
        self.assertTrue(result['stdout_truncated'] and result['stderr_truncated'])
        self.assertEqual(len(result['stdout']), 4096)
        self.assertEqual((result['stdout'][:5], result['stdout'][-3:]), ('start', 'end'))
        result = self.shell.run('sleep 5; echo unexpected', .05)
        self.assertTrue(result['timed_out'])
        self.assertEqual(result['stdout'], '')
        self.assertEqual(result['shell_diagnostics']['fault'], 'timeout')
        self.assertEqual(result['shell_diagnostics']['shell_signal'], 9)
        with self.assertRaisesRegex(RuntimeError, 'shell_exited'):
            self.shell.run('echo ignored', 1)

    def test_explicit_exit_cannot_be_recovered_as_clean_shell(self):
        with self.assertRaisesRegex(RuntimeError, r'^shell_exited:.*:exit_code=9$') as failure:
            self.shell.run('echo private-output >&2; exit 9', 1)
        self.assertNotIn('private-output', str(failure.exception))
        with self.assertRaisesRegex(RuntimeError, '^shell_exited:already_broken$'):
            self.shell.run('true', 1)

    def test_guard_preserves_shell_and_returns_real_failures(self):
        def run(text):
            return self.shell.run(text, 2, guard=True)
        pid = self.shell.check()['shell_pid']
        setup = run("mkdir work && cd work && state=parent\ncat > smoke.sh <<'END'\nset -eu\nexit 3\nEND")
        self.assertFalse(setup['subshell'])
        aborted = run('set -euo pipefail; echo "$state" >> visits; false; touch unexpected')
        self.assertTrue(aborted['subshell'])
        self.assertEqual(aborted['exit_code'], 1)
        self.assertEqual(run('false || exit 7')['exit_code'], 7)
        self.assertEqual(run('exec /bin/false')['exit_code'], 1)
        follow = run('test ! -e unexpected && test "$state" = parent && cat visits')
        self.assertEqual((follow['exit_code'], follow['stdout']), (0, 'parent\n'))
        self.assertEqual(self.shell.check()['shell_pid'], pid)

class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_renewal_tracks_only_owned_handles_during_model_wait(self):
        runtime = AgentEnvRuntime(SimpleNamespace(target={'idax_root': '/unused'}))
        original_wait = asyncio.wait
        ready, resumed = asyncio.Event(), asyncio.Event()
        calls = []

        async def advance(tasks, *, timeout):
            self.assertEqual(timeout, 7200)
            await ready.wait()
            if not calls:
                return set(), tasks
            return await original_wait(tasks, timeout=1)

        async def command(*args):
            calls.append(args)
            if args[0] == 'timeout' and args[1] == 'done':
                await runtime.retire('done')
                raise RuntimeError('already removed')
            if args == ('timeout', 'active', '14400'):
                resumed.set()

        async def work():
            runtime.live.update(done={}, active={})
            ready.set()
            await asyncio.wait_for(resumed.wait(), 1)
            await runtime.retire('active')
            return 'finished'

        runtime.command = command
        with patch('evaluation.workloads.runner.runtime.asyncio.wait', advance):
            self.assertEqual(await runtime.run_with_renewal(work), 'finished')
        self.assertEqual(calls, [('timeout', 'done', '14400'), ('rm', 'done'),
                                 ('timeout', 'active', '14400'), ('rm', 'active')])
        self.assertFalse(runtime.live or runtime._retiring)

    async def test_renewal_failure_drains_engine_cleanup(self):
        runtime = AgentEnvRuntime(SimpleNamespace(target={'idax_root': '/unused'}))
        ready = asyncio.Event()

        async def advance(tasks, *, timeout):
            await ready.wait()
            return set(), tasks

        async def command(*args):
            if args[0] == 'timeout':
                raise RuntimeError('renewal failed')

        async def work():
            runtime.live['active'] = {}
            ready.set()
            try:
                await asyncio.Event().wait()
            finally:
                await runtime.retire('active')

        runtime.command = command
        with patch('evaluation.workloads.runner.runtime.asyncio.wait', advance):
            with self.assertRaisesRegex(RuntimeError, 'renewal failed'):
                await asyncio.wait_for(runtime.run_with_renewal(work), 1)
        self.assertFalse(runtime.live or runtime._retiring)

    async def test_shell_loss_retires_transport_without_leaking_guest_output_or_retrying(self):
        transport = ShellTransport('http://127.0.0.1:1234')
        for detail, expected in [('shell_exited:control:eof:exit_code=9', 'shell_exited:control:eof:exit_code=9'),
                                 ('shell_exited:private-output', 'shell_exited')]:
            transport.endpoints['branch'] = Endpoint(1234, 'fixture')
            transport.locks['branch'] = asyncio.Lock()
            with patch('http.client.HTTPConnection') as connect:
                response = connect.return_value.getresponse.return_value
                response.status = 200
                response.read.return_value = ('{"error":"' + detail + '"}').encode()
                with self.assertRaises(ShellExited) as failure:
                    await transport.exec('branch', dict(command='write'))
                self.assertEqual(str(failure.exception), expected)
                self.assertIsNone(failure.exception.shell_diagnostics)
                self.assertEqual(failure.exception.rpc_phase, 'decode')
                with self.assertRaisesRegex(RuntimeError, 'indeterminate'):
                    await transport.exec('branch', dict(command='write'))
                connect.return_value.request.assert_called_once()
            self.assertFalse(transport.endpoints or transport.locks or transport.connections)


    async def test_failed_or_cancelled_rpc_retains_only_the_active_phase(self):
        transport = ShellTransport('http://127.0.0.1:1234')
        for phase in ('connect', 'send_request', 'response_headers', 'response_body'):
            with self.subTest(phase=phase), patch('http.client.HTTPConnection') as connect:
                transport.endpoints['branch'] = Endpoint(1234, 'fixture')
                transport.locks['branch'] = asyncio.Lock()
                connection = connect.return_value
                response = connection.getresponse.return_value
                response.status = 200
                block = dict(connect=connection.connect, send_request=connection.request,
                             response_headers=connection.getresponse, response_body=response.read)[phase]
                entered = asyncio.Event()
                release = threading.Event()
                loop = asyncio.get_running_loop()

                def stall(*args, **kwargs):
                    loop.call_soon_threadsafe(entered.set)
                    release.wait(2)
                    raise TimeoutError()

                block.side_effect = stall
                task = asyncio.create_task(transport.exec('branch', dict(command='private')))
                try:
                    await asyncio.wait_for(entered.wait(), 1)
                    self.assertEqual(transport.active_phases, {'branch': phase})
                    if phase == 'response_body':
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError) as failure:
                            await task
                        connection.sock.shutdown.assert_called_once_with(socket.SHUT_RDWR)
                    else:
                        release.set()
                        with self.assertRaises(TimeoutError) as failure:
                            await task
                    self.assertEqual(failure.exception.rpc_phase, phase)
                    self.assertFalse(transport.active_phases or transport.connections or transport.endpoints)
                finally:
                    release.set()

    async def test_snapshot_owned_until_all_children_retire(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = SimpleNamespace(target={'idax_root':tmp})
            first, other = AgentEnvRuntime(session), AgentEnvRuntime(session)
            first.live['parent'] = {}
            gate, started = asyncio.Event(), asyncio.Event()

            async def command(*args):
                if args[0] == 'snapshot':
                    return dict(stdout='Created snapshot snap-1')
                if args[0] == 'start':
                    started.set()
                    await gate.wait()
                    return dict(stdout='00000000-0000-4000-8000-000000000001')
                return dict(stdout='')

            async def restore(*args):
                pass

            first.command = command
            snap = await first.snapshot('parent')
            with self.assertRaises(ValueError):
                await other.fork(snap)
            first.shell = SimpleNamespace(restore=restore, snapshots={}, retire=lambda sid: None)
            task = asyncio.create_task(first.fork(snap))
            await started.wait()
            with self.assertRaises(ValueError):
                await first.release(snap)
            gate.set()
            child = await task
            with self.assertRaises(ValueError):
                await first.release(snap)
            await first.retire(child)
            await first.release(snap)
            with self.assertRaises(ValueError):
                await first.release(snap)

    def test_short_disk_reserve_prevents_service_launch(self):
        with tempfile.TemporaryDirectory() as tmp, patch('evaluation_runtime.shutil.disk_usage', return_value=SimpleNamespace(free=10)):
            session = ServiceSession({}, {}, {}, Path(tmp))
            with self.assertRaisesRegex(RuntimeError, 'reserve'):
                session.start()
            cleanup = session.close()
            self.assertTrue(cleanup['credentials_removed'])
            self.assertFalse(cleanup['processes'])
            self.assertFalse(session.created_cgroup)

    def test_isolated_environment_and_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp)/'server'
            file.write_bytes(b'fixture')
            keys = []
            with patch.dict(os.environ, {'IDAX_UNEXPECTED':'yes','DEEPSEEK_API_KEY':'fixture'}):
                for name in MAIN_BACKENDS:
                    profile = get_profile(name)
                    env = service_environment(profile, 1234, 'token', tmp, tmp)
                    self.assertNotIn('IDAX_UNEXPECTED', env)
                    self.assertNotIn('DEEPSEEK_API_KEY', env)
                    if name == UPSTREAM:
                        self.assertFalse(any(k.startswith('IDAX_') for k in env))
                    target = dict(idax_root=tmp, backend=name, build_id='fixture', artifacts={'server':str(file)})
                    keys.append(cache_key(target, profile, {}, [dict(spec=dict(
                        task_id='test', image=dict(reference='local@sha256:'+'a'*64)))])[0])
                    profile['env']['IDAX_BAD'] = 'off'
                    with self.assertRaises(ValueError):
                        validate_profile(profile)
            self.assertEqual(len(set(keys)), len(MAIN_BACKENDS))

    def test_audit_accepts_only_successful_sync_of_owned_backing(self):
        from evaluation.workloads.runner.vm.flush_audit import successful_syncs
        records = ['fsync(8</tmp/foreign/upper.index>) = 0',
                   'fsync(9</tmp/owned/upper.index>) = -1 EIO',
                   'fsync(10</tmp/owned/upper.data>) = 0',
                   'fsync(11</tmp/owned/log>) = 0']
        self.assertEqual(successful_syncs(records, Path('/tmp/owned')), ['upper.data'])
        records.append('fdatasync(9</tmp/owned/upper.index>)     = 0')
        self.assertEqual(successful_syncs(records, Path('/tmp/owned')), ['upper.data', 'upper.index'])

    def test_frozen_manifest_cannot_be_remapped_to_another_image(self):
        from prepared_image_cache import image_reference
        digest = 'sha256:'+'a'*64
        image = dict(reference='localhost/test@'+digest, digest=digest, digest_type='manifest')
        spec = dict(task_id='test', image=image)
        override = dict(source_digest=digest, reference='new/test@sha256:'+'b'*64)
        with self.assertRaisesRegex(ValueError, 'frozen manifest'):
            image_reference(dict(images={'test':override}), dict(spec=spec))
        override['reference'] = 'new/test@'+digest
        self.assertEqual(image_reference(dict(images={'test':override}), dict(spec=spec)), override['reference'])
