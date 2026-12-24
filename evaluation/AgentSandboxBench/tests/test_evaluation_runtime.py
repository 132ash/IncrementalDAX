import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from evaluation_runtime import CommandBackend,registry_environment,service_group
from backend_profiles import get_profile
from evaluation.workloads.runner.backends import MAIN_BACKENDS, UPSTREAM


class Guest:
    def __init__(self,*_,**__):self.active={};self.events=[]
    def start(self,sid,*_):
        if sid in self.active:raise AssertionError('sampler duplicated')
        self.active[sid]=True;self.events.append(('start',sid))
    def stop(self,sid,*_):del self.active[sid];self.events.append(('stop',sid))


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_upstream_requires_campaign_and_matching_settings(self):
        from evaluation_runtime import run_case
        with self.assertRaises(ValueError):
            await run_case(dict(backend=UPSTREAM), {}, {}, {}, None)
        for name in MAIN_BACKENDS:
            for key in ('a_direct_io', 'a_damon'):
                with self.assertRaisesRegex(ValueError, 'A settings differ'):
                    await run_case(dict(backend=name, **{key: False}), {}, {}, {key: True}, None,
                                   engine_factory=object)

    async def test_retired_monitors_fail_before_preparation(self):
        from evaluation_runtime import run_case
        for profile in ('calibrated', 'audit', 'unknown'):
            with self.assertRaisesRegex(ValueError, 'unsupported monitor profile'):
                await run_case(dict(backend=UPSTREAM, monitor_profile=profile), {}, {}, {}, None,
                               engine_factory=object)

    async def test_upstream_damon_requires_capability_and_matching_worker(self):
        with tempfile.TemporaryDirectory() as tmp, patch('sandbox_runtime_monitor.RuntimeMonitor', Guest):
            session = SimpleNamespace(target=dict(idax_root=tmp, manifest_path='fixture'),
                                      kernel=dict(expected_release_prefix='6.1.175'), config=dict(home_path=tmp))
            backend = CommandBackend(session, Path(tmp))
            workload = dict(spec=dict(task_id='test', memory_mib=1024,
                                      image=dict(reference='local/test@sha256:'+'a'*64)))
            caps = dict(has_damon_reclaim=True, percpu_pagelist_high_fraction=0)

            async def command(*args, **kwargs):
                text = ''
                if args[0] == 'start':
                    text = '00000000-0000-4000-8000-000000000001'
                elif args[3:] == ('uname', '-r'):
                    text = '6.1.175'
                elif args[3:5] == ('python3', '-c'):
                    text = json.dumps(caps)
                return dict(exit_code=0, stdout=text, stderr='')

            backend.command = command
            for damon in (False, True):
                session.profile = get_profile(UPSTREAM, a_damon=damon)
                caps.update(damon_enabled='Y' if damon else 'N', kdamond_pid=37 if damon else -1)
                sid = await backend.create(workload)
                self.assertEqual(backend.capabilities[-1]['kdamond_pid'], caps['kdamond_pid'])
                await backend.delete(sid)
                for invalid in (dict(has_damon_reclaim=False), dict(damon_enabled='N' if damon else 'Y'),
                                dict(kdamond_pid=-1 if damon else 37)):
                    with patch.dict(caps, invalid), self.assertRaisesRegex(ValueError, 'DAMON'):
                        await backend.create(workload)
                    self.assertFalse(backend.live)


    async def test_snapshot_failure_survives_monitor_restart_failure(self):
        with tempfile.TemporaryDirectory() as temp,patch('sandbox_runtime_monitor.RuntimeMonitor',Guest):
            backend=CommandBackend(SimpleNamespace(target={'idax_root':temp}),Path(temp))
            backend.live['owned']='workload';backend.guest_monitor.start('owned')
            original=RuntimeError('snapshot lost native index')
            async def command(*args,**kwargs):raise original
            backend.command=command
            with patch.object(backend.guest_monitor,'start',side_effect=RuntimeError('sandbox 404')):
                with self.assertRaises(RuntimeError) as caught:await backend.snapshot('owned')
            self.assertIs(caught.exception,original)
            self.assertIn('sandbox 404',original.__notes__[0])
            self.assertEqual(backend.active_operations,0)

    def test_capability_scoped_daemon_retains_workspace_group_traversal(self):
        with tempfile.TemporaryDirectory() as temp:
            Path(temp).chmod(0o750)
            with patch('evaluation_runtime.os.geteuid',return_value=0):
                self.assertEqual(service_group({'idax_root':temp}),Path(temp).stat().st_gid)
            with patch('evaluation_runtime.os.geteuid',return_value=1000):
                self.assertIsNone(service_group({'idax_root':temp}))

    def test_registry_transport_is_explicit_and_missing_config_fails(self):
        with tempfile.TemporaryDirectory() as temp,patch.dict(os.environ,{},clear=True):
            path=Path(temp)/'regctl.json';path.write_text('{"hosts":{"localhost:15000":{"tls":2}}}\n')
            self.assertEqual(registry_environment({'regctl_config':str(path)}),{'REGCTL_CONFIG':str(path)})
            self.assertEqual(registry_environment({}),{})
            path.unlink()
            with self.assertRaises(FileNotFoundError):registry_environment({'regctl_config':str(path)})


    async def test_observation_waits_for_tools_and_blocks_new_lifecycle_calls(self):
        with tempfile.TemporaryDirectory() as temp,patch('sandbox_runtime_monitor.RuntimeMonitor',Guest):
            backend=CommandBackend(SimpleNamespace(target={'idax_root':temp}),Path(temp))
            entered=asyncio.Event();release=asyncio.Event();events=[]
            from evaluation_runtime import owned_operation
            @owned_operation
            async def operation(self,label):
                events.append(label);entered.set();await release.wait()
            first=asyncio.create_task(operation(backend,'first'));await entered.wait()
            async def observer():
                async with backend.observation_window():events.append('observe');await asyncio.sleep(.01)
            obs=asyncio.create_task(observer());await asyncio.sleep(0)
            second=asyncio.create_task(operation(backend,'second'));await asyncio.sleep(0)
            self.assertEqual(events,['first']);release.set()
            await asyncio.gather(first,obs,second)
            self.assertEqual(events,['first','observe','second'])
