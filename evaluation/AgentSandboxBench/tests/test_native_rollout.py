"""No network or privileged service. Tests use an actual non-interactive Bash."""
import asyncio
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from evaluation_runtime import ServiceSession
from evaluation.rollout.backends import MAIN_BACKENDS, UPSTREAM, get_profile
from evaluation.rollout.vm.guest_shell import PersistentBash
from evaluation.rollout.vm.transport import ShellTransport, offline
from evaluation.rollout.runtime import AgentEnvRuntime, service_environment, validate_profile
from prepared_image_cache import cache_key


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

    def test_stream_truncation_and_foreground_timeout(self):
        result = self.shell.run("printf start; head -c 200000 /dev/zero; printf end; head -c 9000 /dev/zero >&2", 2)
        self.assertEqual((result['stdout_bytes'], result['stderr_bytes']), (200008, 9000))
        self.assertTrue(result['stdout_truncated'] and result['stderr_truncated'])
        self.assertEqual(len(result['stdout']), 4096)
        self.assertEqual((result['stdout'][:5], result['stdout'][-3:]), ('start', 'end'))
        result = self.shell.run('sleep 5; echo unexpected', .05)
        self.assertTrue(result['timed_out'])
        self.assertEqual(result['stdout'], '')
        with self.assertRaisesRegex(RuntimeError, 'shell_exited'):
            self.shell.run('echo ignored', 1)

    def test_explicit_exit_cannot_be_recovered_as_clean_shell(self):
        with self.assertRaisesRegex(RuntimeError, r'^shell_exited:.*:exit_code=9$') as failure:
            self.shell.run('echo private-output >&2; exit 9', 1)
        self.assertNotIn('private-output', str(failure.exception))
        with self.assertRaisesRegex(RuntimeError, '^shell_exited:already_broken$'):
            self.shell.run('true', 1)

    def test_process_signal_and_stream_errors_are_distinct(self):
        for stream in ('control', 'pty', 'stdout', 'stderr'):
            with self.subTest(stream=stream), patch('os.read', return_value=b'') as read:
                with self.assertRaisesRegex(RuntimeError, f'^shell_exited:{stream}:eof$'):
                    self.shell._read(stream, 0, 1)
                read.assert_called_once()
        with patch('os.read', side_effect=OSError(5, 'private-error')):
            with self.assertRaisesRegex(RuntimeError, '^shell_exited:pty:read_errno=5$'):
                self.shell._read('pty', 0, 1)
        self.shell.process.kill()
        self.shell.process.wait(timeout=1)
        with self.assertRaisesRegex(RuntimeError, '^shell_exited:process:signal=9$'):
            self.shell.check()


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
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
        from evaluation.rollout.vm.flush_audit import successful_syncs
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
