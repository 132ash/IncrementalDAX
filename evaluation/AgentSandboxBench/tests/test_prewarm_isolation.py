from contextlib import nullcontext
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from prepared_image_cache import (identity,seal_cache,install_cache,validate_cache,
                                  validate_installed,backing_residency,IDENTITY)
from evaluation_runtime import run_case


class CacheTests(unittest.TestCase):
    def test_pre_run_residency_separates_native_base_from_conversion_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            paths=[]
            for name in ('overlaybd.commit','base.data','base.index','root.nodes','upper.data'):
                path=root/name
                path.write_bytes(b'x')
                paths.append(dict(path=str(path), shared=True, **identity(path)))
            result=backing_residency(dict(files=paths + [paths[1]]))
            groups=result['by_kind']
            self.assertEqual({k:r['files'] for k,r in groups.items()},
                             dict(overlaybd=1,native_base=3,other=1))
            self.assertEqual(result['resident_bytes'],sum(r['resident_bytes'] for r in groups.values()))
            self.assertEqual(groups['native_base']['page_bytes'],3*groups['overlaybd']['page_bytes'])
            self.assertTrue(all(row['resident_bytes']<=row['page_bytes'] for row in groups.values()))

    def test_private_metadata_and_same_inode_bases_survive_runtime_gc(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)/'prep';run=Path(temp)/'run';run.mkdir()
            commit=root/'service/image-cache/commits/sha256-test/overlaybd.commit'
            commit.parent.mkdir(parents=True);commit.write_bytes(b'x'*4096)
            config=root/'service/image-cache/configs/test-image.json';config.parent.mkdir()
            config.write_text(json.dumps(dict(lowers=[dict(file=str(commit))])))
            base=root/'native-cache/base-test';base.mkdir(parents=True)
            (base/'base.data').write_bytes(b'y'*4096);(base/'root.nodes').write_bytes(b'z'*4096)
            (base/'root.json').write_text(json.dumps(dict(sources=[dict(path=str(base/'base.data'))],nodes=[dict(path=str(base/'root.nodes'))])))
            catalog=root/'native-cache/catalog.json'
            catalog.write_text(json.dumps([dict(root=str(base/'root.json'),key=dict(size=4096,
                files=[dict(path=str(p),identity=[identity(p)[k] for k in IDENTITY]) for p in (config,commit)]))]))
            prepared=dict(root=str(root),files=seal_cache(root,'idax'))
            installed=install_cache(prepared,run);validate_installed(installed,run)
            for original in (commit,base/'base.data',base/'root.nodes'):
                self.assertEqual(identity(original),identity(run/original.relative_to(root)))
            new_config=run/config.relative_to(root)
            self.assertNotEqual(identity(config)['inode'],identity(new_config)['inode'])
            self.assertEqual(json.loads(new_config.read_text())['lowers'][0]['file'],str(run/commit.relative_to(root)))
            entry=json.loads((run/'native-cache/catalog.json').read_text())[0]
            self.assertEqual(entry['key']['files'][0]['identity'],[identity(new_config)[k] for k in IDENTITY])
            self.assertEqual(entry['root'],str(run/'native-cache/base-test/root.json'))
            self.assertGreater(backing_residency(installed)['resident_bytes'],0)
            (run/'native-cache/base-extra').mkdir()
            with self.assertRaisesRegex(ValueError,'reconverted'):validate_installed(installed,run)
            (run/'native-cache/base-test/base.data').unlink()
            validate_cache(root,prepared['files'])
            self.assertTrue((base/'base.data').is_file())
            self.assertEqual(json.loads(config.read_text())['lowers'][0]['file'],str(commit))

    def test_rejects_symlink_and_changed_shared_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);commit=root/'service/image-cache/commits/sha256-test/overlaybd.commit'
            commit.parent.mkdir(parents=True);commit.write_bytes(b'x'*4096)
            rows=seal_cache(root,'overlaybd');commit.chmod(0o644);commit.write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError,'identity changed'):validate_cache(root,rows)
            commit.unlink();commit.symlink_to('/etc/hosts')
            with self.assertRaisesRegex(ValueError,'symlinks'):seal_cache(root,'overlaybd')


class IsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_prep_and_eviction_precede_measured_cgroup_and_clock(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);events=[]
            class Session:
                def __init__(self,*_):self.cgroup=root/'group';self.binding=None;self.config={}
                def start(self):events.append('measured_cgroup_and_service')
                def close(self):return dict(processes=[],errors=[])
            class Backend:
                def __init__(self,*_):
                    self.kernel_releases=set();self.observations=[];self.capabilities=[];self.ksm_states=[]
                    self.max_live=0;self.owned_devices=set();self.live={};self.pfn_pool_prewarm_ns=0
                async def prepare_pfn_pool(self):events.append('probe_ready')
                async def close(self):events.append('probe_close')
            class Monitor:
                def __init__(self,*_,**__):events.append('monitor')
                def stop(self):return dict(memory_peak_bytes=1234)
            class Engine:
                def __init__(self,*_,**__):pass
                async def run(self,*_):
                    events.append('rollout_clock');return dict(status='PASS',elapsed_ns=123)
            async def prepare(*_):
                events.extend(['prep_cgroup','conversion','prep_close'])
                return dict(root=temp,files=[],image_prewarm_elapsed_ns=999,reused=False,preparation_cgroup='prep-only')
            def residency(*_,evict=False):
                events.append('fadvise_and_cold_check' if evict else 'pre_rollout_residency')
                return dict(resident_bytes=0,files=[])
            original=Path.write_text
            def write(path,text,*args,**kwargs):
                if str(path)=='/proc/sys/vm/drop_caches':events.append('drop_caches');return len(text)
                return original(path,text,*args,**kwargs)
            workload=dict(spec=dict(task_id='fixture',memory_mib=2048,branch_type='cold',image={}))
            from contextlib import ExitStack
            with ExitStack() as stack:
                replacements=dict(ServiceSession=Session,CommandBackend=Backend,CgroupMonitor=Monitor,RolloutEngine=Engine,
                    ensure_prepared_image_caches=prepare,load_kernel_profile=lambda _:dict(sha256='kernel'),
                    verify_kernel_artifact=lambda _:None,writer_lock=lambda:nullcontext(),
                    ksm_lease=lambda _:nullcontext({}),parameter_lease=lambda _:nullcontext({}),
                    install_cache=lambda *_:dict(root=temp,files=[],native_bases=[]),
                    backing_residency=residency,validate_installed=lambda *_:None,validate_cache=lambda *_:None)
                for name,value in replacements.items():stack.enter_context(patch('evaluation_runtime.'+name,value))
                stack.enter_context(patch('evaluation_runtime.os.sync',lambda:events.append('sync')))
                stack.enter_context(patch.object(Path,'write_text',write))
                result=await run_case(dict(backend='idax-full'),workload,dict(mode='cold-grpo'),
                    dict(kernel_profile='profile'),root/'output')
            self.assertEqual(result['status'],'PASS',result)
            self.assertEqual(events[:10],['prep_cgroup','conversion','prep_close','sync','drop_caches',
                'fadvise_and_cold_check','measured_cgroup_and_service','pre_rollout_residency','probe_ready','monitor'])
            self.assertLess(events.index('monitor'),events.index('rollout_clock'))
            self.assertEqual(result['elapsed_ns'],123)
            self.assertEqual(result['image_prewarm_elapsed_ns'],999)
            self.assertEqual(result['memory_peak_bytes'],1234)
            self.assertEqual(result['pre_run_backing_resident_bytes'],0)
