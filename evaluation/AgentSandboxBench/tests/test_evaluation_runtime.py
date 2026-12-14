import asyncio
import json
import os
from pathlib import Path
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from evaluation_runtime import CommandBackend,registry_environment,service_group,prefault_readback,ksm_launcher,ksm_process_state
from rollout_engine import RolloutEngine
from backend_profiles import get_profile
from evaluation.rollout.backends import MAIN_BACKENDS, UPSTREAM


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

    async def test_probe_ready_precedes_concurrent_censuses_and_immediate_pause(self):
        with tempfile.TemporaryDirectory() as temp,patch('sandbox_runtime_monitor.RuntimeMonitor',Guest):
            root=Path(temp);events=[];active=0;maximum=0
            session=SimpleNamespace(target=dict(idax_root=temp,guest_census_helper='attested'),
                config=dict(home_path=temp),binding=SimpleNamespace(resolve=lambda sid:dict(api_socket=sid,pid={'one':11,'two':12}[sid])))
            backend=CommandBackend(session,root);backend.live={'one':{},'two':{}}
            async def prepare():events.append('ready');backend.pfn_pool='ready pool'
            async def command(*args,**kwargs):
                nonlocal active,maximum
                self.assertEqual(events[0],'ready');active+=1;maximum=max(maximum,active)
                await asyncio.sleep(.005);active-=1;events.append('census')
                return dict(stdout=json.dumps(dict(regular_file_ranges=[])))
            class API:
                def __init__(self,*_):pass
                def request(self,method,*_args,**_kw):
                    if method=='PATCH':events.append('pause_or_resume')
                def getresponse(self):return SimpleNamespace(status=200,read=lambda:b'[]')
                def close(self):pass
            def calibrate(binding,configs,out,*,pause,resume,census_done_ns,probe_pool,vmm_pids,**_):
                import time
                self.assertEqual(probe_pool,'ready pool');self.assertEqual(events,['ready','census','census'])
                self.assertEqual(vmm_pids,[11,12])
                self.assertLess(time.monotonic_ns()-census_done_ns,100_000_000)
                pause();resume();out.mkdir();return dict(monitor_pause_ns=1)
            backend.prepare_pfn_pool=prepare;backend.command=command
            with patch('evaluation_runtime.UnixHTTP',API),patch('host_backing_pfn_batch.parallel_calibration',calibrate):
                await backend._calibrate('after_fork_ready')
            self.assertEqual(maximum,2)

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

    def test_ksm_enrollment_is_required_and_launcher_preserves_vmm_arguments(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);(root/'42').mkdir();stat=root/'42/ksm_stat'
            stat.write_text('ksm_merge_any: no\nksm_mergeable: no\n')
            with self.assertRaises(ValueError):ksm_process_state(42,True,root)
            self.assertEqual(ksm_process_state(42,False,root)['ksm_merge_any'],'no')
            stat.write_text('ksm_merge_any: yes\nksm_mergeable: yes\n')
            self.assertEqual(ksm_process_state(42,True,root)['ksm_mergeable'],'yes')
            code=Path(ksm_launcher('/owned/firecracker',root)).read_text()
            with patch('ctypes.CDLL') as lib,patch('os.execv') as execute,patch('sys.argv',['launcher','--api-sock','socket']):
                lib.return_value.prctl.side_effect=[0,1];exec(compile(code,'launcher','exec'),{})
                execute.assert_called_once_with('/owned/firecracker',['/owned/firecracker','--api-sock','socket'])
            with patch('ctypes.CDLL') as lib,patch('os.execv') as execute:
                lib.return_value.prctl.return_value=-1
                with self.assertRaises(OSError):exec(compile(code,'launcher','exec'),{})
                execute.assert_not_called()

    def test_prefault_parameter_requires_actual_restore_budget_receipts(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'timeline.jsonl'
            for budget,prefault,accepted in ((0,0,True),(131072,4096,True),(131072,131073,False),(2,0,False)):
                path.write_text(json.dumps(dict(event='child_restore_windows',budget_bytes=budget,prefault_bytes=prefault))+'\n')
                if accepted:self.assertEqual(prefault_readback(path,budget)[0]['prefault_bytes'],prefault)
                else:
                    with self.assertRaises(ValueError):prefault_readback(path,131072)
            path.write_text('')
            with self.assertRaises(ValueError):prefault_readback(path,0)

    async def test_retired_guests_have_an_observed_empty_file_cache_set(self):
        with tempfile.TemporaryDirectory() as temp,patch('sandbox_runtime_monitor.RuntimeMonitor',Guest):
            root=Path(temp);session=SimpleNamespace(target=dict(idax_root=temp,guest_census_helper='attested'),
                config=dict(home_path=temp),binding=object())
            backend=CommandBackend(session,root)
            def calibrate(binding,configs,out,*,guest_file_pfns,**kwargs):
                out.mkdir();pages=guest_file_pfns()
                return dict(file_cache_pfn_bytes=None if pages is None else len(pages)*4096,monitor_pause_ns=0)
            with patch('host_backing_pfn_batch.parallel_calibration',calibrate):
                self.assertEqual((await backend._calibrate('all_done'))['file_cache_pfn_bytes'],0)
                del session.target['guest_census_helper']
                self.assertIsNone((await backend._calibrate('without_helper'))['file_cache_pfn_bytes'])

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

    async def test_cli_lifecycle_guest_program_upload_and_sampler_quiescence(self):
        with tempfile.TemporaryDirectory() as temp,patch('sandbox_runtime_monitor.RuntimeMonitor',Guest),patch.dict(os.environ,{'ASB_TEST_UNSET':'inherited'}):
            root=Path(temp);session=SimpleNamespace(target={'idax_root':temp, 'manifest_path':'fixture'},env=dict(os.environ),
                profile=get_profile('idax-full'),kernel={'expected_release_prefix':'6.19.9'},config={'home_path':temp})
            backend=CommandBackend(session,root);calls=[];number=0
            limits = dict(tools_readahead_kib=128, root_readahead_kib=128, percpu_pagelist_high_fraction=128)
            async def command(*args,**kwargs):
                nonlocal number
                calls.append(args);text=''
                if args[0]=='start':number+=1;text=f'00000000-0000-4000-8000-{number:012}'
                elif args[:2]==('snapshot','create'):
                    self.assertNotIn(args[2],backend.guest_monitor.active);text='Created snapshot snap-1'
                elif args[0]=='exec':
                    if args[3:]==('uname','-r'):text='6.19.9-idax-asb-guest'
                    elif args[3:5]==('python3','-c'):
                        if args[5].startswith('# ASB_CAPABILITIES'):
                            compile(args[5], '<guest-probe>', 'exec')
                            return dict(exit_code=0,stdout=json.dumps(dict(has_damon_reclaim=True,damon_enabled='N',kdamond_pid=-1,**limits)),stderr='')
                        proc=await asyncio.create_subprocess_exec(sys.executable,'-c',args[5],stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
                        out,err=await proc.communicate();self.assertEqual(proc.returncode,0,err.decode());text=out.decode()
                    elif args[3]=='cat':text='N'
                return dict(exit_code=0,stdout=text,stderr='')
            backend.command=command
            workload=dict(spec=dict(task_id='test',memory_mib=2048,image={'reference':'local/test@sha256:'+'a'*64}),
                files={'001.payload':'payload'},steps=[dict(id='a',command='printf setup'),
                    dict(id='b',command='test -z "${ASB_TEST_UNSET+x}" && test "$ASB_TEST_SET" = pinned && pwd',
                         cwd=temp,env={'ASB_TEST_SET':'pinned'},unset_env=['ASB_TEST_UNSET'])],setup_checkpoint_step=1)
            result=await RolloutEngine(backend).run(workload,dict(mode='setup-prefix-grpo',group_size=2))
            self.assertEqual(result['status'],'PASS',result)
            self.assertEqual(result['completed_rollouts'],2)
            self.assertEqual([t['result']['stdout'].strip() for t in result['tools'][-2:]],[temp,temp])
            self.assertFalse(backend.live);self.assertFalse(backend.snapshots);self.assertFalse(backend.guest_monitor.active)
            self.assertTrue(any(c[:2]==('template','delete') for c in calls))
            bundle=next(root.glob('inputs-*.tar'))
            with tarfile.open(bundle) as archive:self.assertEqual(archive.getnames(),['001.payload'])
            self.assertTrue(any(c[0]=='upload' and str(c[-1])=='/opt/asb-input/replay.tar' for c in calls))
            for key in list(limits):
                for bad in (None, 8192):
                    with self.subTest(key=key, bad=bad), patch.dict(limits, {key: bad}):
                        with self.assertRaisesRegex(ValueError, key):
                            await backend.create(workload)
                        self.assertFalse(backend.live)
            session.profile['env']['IDAX_SHORT_READ_MAX']='65536'
            with self.assertRaisesRegex(ValueError,'short-read knob'):await backend.create(workload)
            self.assertFalse(backend.live)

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
