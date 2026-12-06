#!/usr/bin/env python3
"""Compact catalog, access and fanout comparison on the isolated KVM host."""
import argparse
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import sys
from implementation_paths import arguments, assignments, early, forward, select_support
EXPLICIT=early(sys.argv[1:])
FROZEN=dict(EXPLICIT)
CANDIDATES=tuple('prep-'+mode for mode in ('off','record','sync','idle','runtime','combined'))
if '--variant' in sys.argv and sys.argv[sys.argv.index('--variant')+1] in FROZEN:
    _frozen=Path(__file__).resolve().parents[2]/FROZEN[sys.argv[sys.argv.index('--variant')+1]]
    os.environ['IDAX_CONTROL_ROOT']=str(_frozen/'linux/qemu')
    os.environ['IDAX_GUEST_SCRIPTS']=str(_frozen/'performance/scripts')
    if sys.argv[sys.argv.index('--variant')+1] in EXPLICIT:select_support(_frozen)
from memory_footprint import phase,cache_observation,source_manifest
from native_stages import ROOT, Session, prepare, cold_fixture, durable, observe
from native_e1 import run, save, Guest, Native, OverlayBD
from native_e2 import close_runtime
from native_catalog import NativeCatalog
BLOCK_INDEX_ENABLED=getattr(sys.modules['native_catalog'],'BLOCK_INDEX_ENABLED',False)

class DemandSession(Session):
    def initial_catalog(self, layouts, image_bytes):
        catalog_type=NativeCatalog
        if BLOCK_INDEX_ENABLED:
            from native_block import BlockCatalog
            catalog_type=BlockCatalog
        self.catalog=catalog_type(self.bindings) if self.bindings else None
        if not self.catalog:return {}
        if getattr(self,'compact','on')=='off':
            from compact_catalog import DictRecords
            self.catalog.records=DictRecords()
        self.catalog.min_native_bytes=getattr(self,'min_native_bytes',0)
        self.catalog.seed_mode=getattr(self,'descriptors','full')
        self.call('freeze')
        try:
            if BLOCK_INDEX_ENABLED:
                result=self.catalog.associate(initial=True)
            elif getattr(self,'prepared',None):
                paths=[row['file'] for row in json.loads((self.backend.directory/'image.json').read_text())['lowers']]
                result=self.catalog.load_prepared(self.prepared,paths,binary=self.catalog_format=='prepared-binary')
            else:result=self.catalog.publish(layouts,image_bytes)
        except BaseException:
            # The owner tears down the frozen VM and all bindings on failure.
            raise
        else:
            self.call('thaw')
            return result

    def checkpoint(self, names, generation, fanout=False, hold_frozen=False):
        result=super().checkpoint(names,generation,fanout=fanout,hold_frozen=hold_frozen)
        if self.catalog:result.update(result['handoff'])
        if self.bindings and getattr(self,'memory_optimized',False):
            started=time.perf_counter_ns()
            proven=result.get('retirement_proven',False)
            audit=proven and getattr(self,'verify_retirement',False)
            if audit:
                self.bindings.manager._refresh()
                assert all(b['refs']>0 for b in self.bindings.manager.bindings),self.bindings.manager.bindings
            retired=[] if proven else self.bindings.reclaim()
            rows=self.bindings.manager.bindings
            result['retirement']=dict(bindings=retired,elapsed_ns=time.perf_counter_ns()-started,
                live_bindings=len(rows),aperture_bytes=sum(b['length'] for b in rows),
                zero_reference_bindings=0 if proven else sum(b['refs']==0 for b in rows),
                query_skipped=proven and not audit,reference_proof=proven,proof_audited=audit)
        if getattr(self.backend,'block_gc',None):
            result['block_gc']=self.backend.block_gc.collect()
        return result



def direct_fds(session):
    pid=session.backend.pid if session.system=='native' else __import__('metrics').daemon_pid(session.backend.process.pid,'uvm-ublk-daemon')
    rows=[]
    for p in Path(f'/proc/{pid}/fd').iterdir():
        try:
            name=os.readlink(p)
            if not name.endswith('.data'):continue
            flags=int(next(l.split()[1] for l in Path(f'/proc/{pid}/fdinfo/{p.name}').read_text().splitlines() if l.startswith('flags:')),8)
            rows.append(dict(path=name,direct=bool(flags&os.O_DIRECT),flags=flags))
        except FileNotFoundError:pass
    assert rows and all(r['direct'] for r in rows),rows
    return rows


def block_io():
    rows={}
    for disk in Path('/sys/class/block').glob('vd?'):
        values=[int(x) for x in (disk/'stat').read_text().split()]
        rows[disk.name]=dict(read_requests=values[0],read_bytes=values[2]*512,write_bytes=values[6]*512)
    return rows


def sample(work,output,raw,packed,layouts,system,pair,args):
    if args.stage == 'agent-replay' and args.agent_mode in ('grpo','bpo','tvcache','tvcache-parallel'):
        from rl_rollout import sample as rollout_sample
        return rollout_sample(work,output,raw,packed,system,pair,args,DemandSession)
    sessions=[];label=f'{args.stage}-{pair}-{args.variant}';result=dict(system=system,variant=args.variant,pair=pair,configuration=dict(reclaim=args.reclaim,descriptors=args.descriptors,source_policy=args.source_policy,dense_hint_bytes=args.dense_hint_bytes,hint_cache=args.hint_cache,catalog_format=args.catalog_format if args.variant in ('native',*CANDIDATES,*FROZEN) else 'legacy',source_bindings=args.source_bindings if args.variant in ('native',*CANDIDATES,*FROZEN) else 'windows',compact=args.compact,stagger_ms=args.stagger_ms,min_native_bytes=args.min_native_bytes))
    result['configuration'].update(prepare_mode=args.prepare_mode,idle_seconds=args.idle_seconds,early_arrival_ms=args.early_arrival_ms,no_final_fanout=args.no_final_fanout,readonly_tools=args.readonly_tools,fanout_pipeline=args.fanout_pipeline)
    result['configuration']['ram_writeback']=args.ram_writeback
    result['configuration']['catalog_retirement']=args.catalog_retirement
    result['requested_configuration']=result['configuration'].copy()
    result['requested_configuration']['ram_writeback']=args.requested_ram_writeback
    optimized=args.variant in ('native',*CANDIDATES,*FROZEN)
    if not optimized:
        result['configuration'].update(reclaim='off',descriptors=None,source_policy=None,dense_hint_bytes=None,
            hint_cache=None,compact=None,min_native_bytes=0)
    work.mkdir()
    if args.stage.startswith(('trajectory-','lightweight-')) or args.stage in ('smoke','startup-read','write-regression','checkpoint-faults','rollout','startup-lifecycle','agent-replay'):
        from checkpoint_implementation import capture
        result['implementation_inventory']=capture(ROOT,output,label,args)
    monitor=None;cache=None;startup_probe=None;prepared=None
    from sparse_agent import Monitor,host_cpu
    monitor=Monitor(Path('/sys/fs/cgroup')/label,sessions,work,memory=False)
    args.phase_hook=lambda name:phase(result,name,monitor)
    try:
        result['cold_body']=cold_fixture(packed)
        import startup_inputs
        use_prepared=args.variant in ('native',*CANDIDATES,*FROZEN) and args.catalog_format!='legacy' and not BLOCK_INDEX_ENABLED
        input_path=args.prepared if use_prepared else args.manifest
        result['cold_manifest']=startup_inputs.cold_file(input_path) if system=='native' or args.detail_cache else None
        if args.startup_profile:
            from startup_profile import StartupProfile
            startup_probe=StartupProfile(args.startup_profile,output,label,cpu_path=monitor.path)
            startup_probe.start(DemandSession)
        cpu_start={k:int(v) for k,v in (line.split() for line in (monitor.path/'cpu.stat').read_text().splitlines())}
        host_cpu_start=host_cpu()
        started=time.perf_counter_ns();startup_started=started
        begin=time.perf_counter_ns()
        prepared=None
        if use_prepared:
            from prepared_catalog import PreparedCatalog,policy
            prepared=PreparedCatalog(args.prepared,policy(args),raw.stat().st_size)
            manifest={'files':[]}
        else:manifest=startup_inputs.read_manifest(args.manifest) if (system=='native' or args.detail_cache) and not BLOCK_INDEX_ENABLED else {'files':[]}
        layouts=manifest['files'];args.source_runs=manifest.get('sources',[])
        result['manifest_load_ns']=time.perf_counter_ns()-begin
        del manifest
        s=DemandSession(work/'parent',raw,packed,system,args);sessions.append(s)
        s.descriptors=args.descriptors if optimized else 'full'
        s.compact=args.compact if optimized else 'on'
        s.min_native_bytes=args.min_native_bytes if optimized else 0
        s.prepared=prepared;s.catalog_format=args.catalog_format
        s.catalog_input_path=input_path if system=='native' else None
        shared_started=time.perf_counter_ns()
        result['initial']=s.initial_catalog(layouts,raw.stat().st_size)
        if optimized and args.source_policy=='adaptive':
            policy=dict(enabled=True,ranges=s.catalog.dense_ranges)
            if args.dense_hint_bytes!=262144:policy['dense-hint-bytes']=args.dense_hint_bytes
            s.guest.vm.qmp.execute('x-idax-source-policy',policy);s.guest.source_policy=policy
            result['source_policy']=policy
        if optimized:result['policy_cache']=s.call('catalog-policy-cache',enabled=args.hint_cache=='on')
        s.memory_optimized=optimized
        s.guest.active_descriptors=optimized
        if not args.detail_cache:
            layouts.clear()
            import gc,ctypes
            gc.collect();ctypes.CDLL(None).malloc_trim(0)
        result['startup_ns']=time.perf_counter_ns()-startup_started
        result['shared_initialization_ns']=(time.perf_counter_ns()-shared_started+result['manifest_load_ns']) if system=='native' else 0
        if startup_probe:
            startup_probe.close()
            result['startup_profile']=startup_probe.result(s.guest)
            save(output/(label+'-startup.json'),dict(startup_ns=result['startup_ns'],
                shared_initialization_ns=result['shared_initialization_ns'],manifest_load_ns=result['manifest_load_ns'],initial=result['initial'],startup_profile=result['startup_profile']))
            startup_probe=None
        phase(result,'ready',monitor)
        if optimized:result['catalog_ready']=s.call('catalog-state');result['registration_ready']=s.call('catalog-registration')
        if optimized and args.reclaim!='off':
            from source_cache import SourceCache
            cache=SourceCache(sessions,args.reclaim=='budget')
            args.source_cache=cache
        if args.stage in ('branch','app-branch','trajectory-a','trajectory-b','trajectory-large','agent-replay'):
            from sparse_agent import pin
            pin(s,0)
        result['data_fds']=direct_fds(s)
        s.call('mapping-ready')
        if args.stage=='agent-replay':
            from agent_replay import replay
            result['replay']=replay(s,sessions,work,output,raw,packed,system,pair,args,startup_started)
            result['replay_cpu_us']=result['replay']['finish_cpu_us']-cpu_start['usage_usec']
            if args.prefault_group_check:
                from prefault_group_check import check
                result['prefault_group_check']=check(sessions[1],result['replay']['fanout']['memory_save'])
        elif args.stage.startswith('trajectory-'):
            from checkpoint_trajectory import trajectory
            result['trajectory']=trajectory(s,sessions,work,output,raw,packed,system,pair,args)
            result['trajectory_wall_ns']=result['trajectory']['end_ns']-startup_started
            suffix=next((p for p in result['phases'] if p['name'] in ('suffix-complete','tools-complete')),None)
            if suffix:
                result['trajectory_cpu_us']=suffix['cpu']['usage_usec']-cpu_start['usage_usec']
                result['host_cpu_ms']=(suffix['host_cpu']['active_ticks']-host_cpu_start['active_ticks'])*1000/host_cpu_start['hz']
        elif args.stage in ('app','profile','train'):
            fixture=json.loads((ROOT/'build/sparse-agent-fixtures/xarray-6992/fixture.json').read_text())
            s.call('agent-setup',env=fixture['env'],baseline={'offline':[]},discover=False)
            command='cd /testbed && /opt/miniconda3/envs/testbed/bin/python -c "import numpy, xarray; print(xarray.__version__)"'
            actions=[('import-cold',command),('import-hot',command),
                ('small-files',"cd /testbed && grep -R -n 'def groupby' xarray/core"),
                ('groupby-tests',"cd /testbed && /opt/miniconda3/envs/testbed/bin/python -m pytest xarray/tests/test_groupby.py -k 'dropna or nan' -q")]
            if args.stage=='train':actions=actions[:1]
            if args.stage=='profile':
                result['actions']=[dict(name='cold',**s.call('agent-action',command=command,timeout_seconds=120))]
                from native_mapping_trace import Trace
                ram_trace=Trace(s.guest,dict(gpa=0,length=32<<30),output,label+'-ram',buffer_kb=32768)
                result['trace_functions']=s.call('catalog-trace',enabled=True)
                result['actions'].append(dict(name='hot-graph',**s.call('agent-action',command=command,timeout_seconds=120)))
                result['ram_trace']=ram_trace.close()
                (output/(label+'.ftrace')).write_text(s.call('catalog-trace',enabled=False)['trace'])
                traced=s.call('agent-action',command=command,diagnostic=True,timeout_seconds=120)
                (output/(label+'.strace')).write_text(traced.pop('trace'))
                result['actions'].append(dict(name='hot-strace',**traced))
            else:
                result['actions']=[]
                access_trace=args.detail_cache and optimized
                for name,cmd in actions:
                    if access_trace:s.call('catalog-access-trace',enabled=True)
                    before_io=block_io()
                    result['actions'].append(dict(name=name,**s.call('agent-action',command=cmd,timeout_seconds=120)))
                    if name=='import-cold':result['first_tool_end_to_end_ns']=time.perf_counter_ns()-startup_started
                    result['actions'][-1]['disk_io']={device:{k:v-before_io[device][k] for k,v in row.items()} for device,row in block_io().items()}
                    phase(result,name,monitor)
                    if access_trace:
                        from memory_footprint import source_access_trace
                        started=time.perf_counter_ns();trace=s.call('catalog-access-trace',enabled=False)
                        path=output/(label+'-'+name+'-source.trace');path.write_text(trace['trace'])
                        value=source_access_trace(trace['trace'])
                        import re
                        lost=sum(int(n) for stats in trace['cpu_stats'].values() for n in re.findall(r'(?m)^(?:overrun|commit overrun|dropped events):\s*(\d+)',stats))
                        assert not lost,dict(lost_source_events=lost)
                        result.setdefault('source_access_trace',[]).append(dict(action=name,file=path.name,
                            collection_ns=time.perf_counter_ns()-started,cpu_stats=trace['cpu_stats'],**value))
                    if cache and args.reclaim!='inference':cache.reclaim(name)
            assert all(r['exit_code']==0 and not r['timeout'] for r in result['actions']),result['actions']
            if cache and args.reclaim=='inference':
                result['inference_reclaim']=cache.reclaim('inference')
                phase(result,'inference-reclaimed',monitor)
            result['checkpoint']=s.checkpoint([],1)
            phase(result,'checkpoint',monitor)
            from memory_footprint import trim_controller
            result['controller_reclaim']=trim_controller()
            phase(result,'controller-reclaimed',monitor)
            result['memory']=observe([s],output,label,'testbed/xarray/core/groupby.py')
            save(output/(label+'-partial.json'),result)
            s.call('agent-teardown')
        elif args.stage in ('branch','app-branch'):
            from demand_branch import branch
            result['branch']=branch(s,sessions,work,output,raw,packed,system,args)
        elif args.stage=='rollout':
            from memory_rollout import rollout
            result['rollout']=rollout(s,sessions,work,output,raw,packed,system,args)
        elif args.stage=='startup-read':
            from startup_read import combined_reads
            result['combined_read']=combined_reads(s,packed,system)
            phase(result,'regression-complete',monitor)
            result['regression_cpu_us']=result['phases'][-1]['cpu']['usage_usec']-cpu_start['usage_usec']
            result['regression_wall_ns']=result['phases'][-1]['ns']-startup_started
            result['host_cpu_ms']=(result['phases'][-1]['host_cpu']['active_ticks']-host_cpu_start['active_ticks'])*1000/host_cpu_start['hz']
            result['memory']=observe([s],output,label,'shared')
        elif args.stage=='startup-lifecycle':
            from startup_lifecycle import lifecycle
            result['lifecycle']=lifecycle(s,sessions,work,output,raw,packed,args)
        elif args.stage=='checkpoint-faults':
            from checkpoint_faults import faults
            result['faults']=faults(s,sessions,work,output,raw,packed,args)
        elif args.stage=='write-regression':
            from checkpoint_write import writes
            result['writes']=writes(s,diagnostic=args.tool_diagnostic,output=output,label=label)
            phase(result,'regression-complete',monitor)
            result['regression_cpu_us']=result['phases'][-1]['cpu']['usage_usec']-cpu_start['usage_usec']
            result['regression_wall_ns']=result['phases'][-1]['ns']-startup_started
            result['host_cpu_ms']=(result['phases'][-1]['host_cpu']['active_ticks']-host_cpu_start['active_ticks'])*1000/host_cpu_start['hz']
            result['memory']=observe([s],output,label,'write-shared-mmap-periodic')
        elif args.stage=='sparse':
            from sparse_agent import process_io, processes
            from prepare import cached_bytes
            before={r['pid']:process_io(r['pid']) for r in processes([s])}
            indices=[(37+n*40503)%65536 for n in range(1024)]
            disk_before=block_io()
            s.call('mapping-open',file='shared',aliases=1)
            result['cold']=s.call('mapping-scan',file='shared',pages=indices)
            result['hot']=s.call('mapping-scan',file='shared',pages=indices)
            result['io']=[dict(role=r['role'],delta={k:v-before[r['pid']][k] for k,v in process_io(r['pid']).items()}) for r in processes([s])]
            result['disk_io']={name:{k:v-disk_before[name][k] for k,v in row.items()} for name,row in block_io().items()}
            result['pattern']='1024 unique pages: (37 + n * 40503) mod 65536'
            result['requested_bytes']=len(indices)*4096
            result['host_body_cached_bytes']=cached_bytes(packed/'base.data')
            result['memory']=observe([s],output,label,'shared')
            result['counters']=s.call('mapping-counters',file='shared')
        elif args.stage=='lightweight-k3':
            from lightweight_k3 import run as run_k3
            result['mechanism']=run_k3(s,sessions,DemandSession,work,raw,packed,args,output,label)
        elif args.stage=='lightweight-k1':
            from lightweight_k1 import run as run_k1
            result['mechanism']=run_k1(s,diagnostic=args.checkpoint_diagnostic)
        elif args.stage.startswith('lightweight-k2-'):
            from lightweight_k2 import run as run_k2
            result['mechanism']=run_k2(sessions,DemandSession,work,raw,packed,system,args,prepared,output,label,monitor)
        elif args.stage=='smoke':
            def audit_index(name):
                if args.checkpoint_diagnostic and system=='native':
                    result.setdefault('catalog_index_audits',{})[name]=s.call('catalog-index-audit')
            result['parallel_first']=s.call('catalog-parallel-first',file='chain',native=system=='native')
            s.call('mapping-open',file='shared',aliases=2)
            result['cold']=s.call('mapping-scan',file='shared')
            s.call('mapping-verify',file='shared')
            s.call('mapping-write',file='shared',bytes=4<<20,byte=82)
            audit_index('written')
            result['checkpoint1']=s.checkpoint([],1)
            audit_index('published')
            s.call('mapping-verify',file='shared')
            result['exercise']=s.call('catalog-exercise',phase=1)
            audit_index('exercise')
            result['checkpoint2']=s.checkpoint([],2,fanout=True)
            audit_index('handoff')
            if system=='native' and getattr(s.guest,'prefault_fd',False):
                from checkpoint_wire_check import check
                result['prefault_wire']=check(s.guest)
            s.call('mapping-verify',file='shared')
            result['exercise2']=s.call('catalog-exercise',phase=2)
            result['lifecycle']=s.call('mapping-lifecycle',file='chain',stage='open')
            audit_index('unlink')
            result['checkpoint3']=s.checkpoint([],3)
            audit_index('republished')
            result['reclaim_after_publication']=s.call('catalog-reclaim',native=system=='native')
            result['lifecycle_reopen']=s.call('mapping-lifecycle',file='chain',stage='verify')
            result['hot']=s.call('mapping-scan',file='shared')
            result['repeat']=s.call('mapping-scan',file='shared')
            result['counters']=s.call('mapping-counters',file='shared')
        else:
            result['access']=[]
            for name,kind in [('shared','mmap'),('chain','read')]:
                if kind=='mmap':
                    begin=time.perf_counter_ns();s.call('mapping-open',file=name,aliases=1)
                    first=s.call('mapping-scan',file=name);first['with_open_ns']=time.perf_counter_ns()-begin
                    repeat=s.call('mapping-scan',file=name)
                    s.call('mapping-close',file=name)
                    s.call('mapping-open',file=name,aliases=1)
                    mapping=s.call('mapping-scan',file=name)
                    s.call('mapping-verify',file=name)
                else:
                    if system=='native':
                        s.guest.vm.qmp.execute('x-idax-drop-mappings')
                        if s.guest.lightweight_features.get('retained_hints'):
                            s.guest.vm.qmp.execute('x-idax-reset-hints')
                    result['read_cold_reset']=cold_fixture(packed)
                    before_io=block_io()
                    first=s.call('read',file=name)
                    first['disk_io']={device:{k:v-before_io[device][k] for k,v in row.items()} for device,row in block_io().items()}
                    repeat=s.call('read',file=name);mapping={}
                    s.call('verify',file=name)
                result['access'].append(dict(file=name,kind=kind,cold=first,hot=repeat,mapping_cold=mapping))
            result['counters']=s.call('mapping-counters',file='shared')
        phase(result,'observation-complete',monitor)
        if optimized:result['catalog_final']=s.call('catalog-state');result['registration_final']=s.call('catalog-registration')
        if cache:result['source_reclaim']=cache.close();cache=None
        if args.detail_cache and args.stage in ('app','app-branch','train') and system=='overlaybd':
            result['common_cache']=cache_observation(sessions,layouts,args.source_runs)
        if args.detail_cache and system=='native':
            started=time.perf_counter_ns()
            result['native_heat']=dict(schema_version=2,prepared=s.catalog.hot())
            if optimized:
                active=s.catalog.active()
                result['native_heat']['pte_publish']=s.call('catalog-hot',files=active,flags=16)['rows']
                result['native_heat']['mmap_demand']=s.call('catalog-hot',files=active,flags=4)['rows']
                result['native_heat']['read_copy']=s.call('catalog-hot',files=active,flags=8)['rows']
            result['native_heat']['observation_ns']=time.perf_counter_ns()-started
        result['final_data_fds']=[dict(instance=session.work.name,files=direct_fds(session)) for session in sessions]
        if system=='native':result['mapping']=s.guest.vm.qmp.execute('x-idax-query-mapping')
        save(output/(label+'-partial.json'),result)
        stop_started=time.perf_counter_ns()
        result['stopped']=[session.stop() for session in sessions]
        result['guest_stop_ns']=time.perf_counter_ns()-stop_started
        if monitor:
            if monitor.error:raise RuntimeError(monitor.error)
            result['sampled_peak_cgroup_bytes']=max(r['current'] for r in monitor.rows)
            result['peak_cgroup_bytes']=int((monitor.path/'memory.peak').read_text())
        save(output/(label+'.json'),result)
    finally:
        if startup_probe:startup_probe.close()
        if cache:cache.close()
        if monitor:shutil.copyfile(work/'trend.jsonl',output/(label+'-trend.jsonl'))
        try:close_runtime(work,output,label,[s.guest for s in sessions if s.guest],[s.backend for s in sessions if s.backend])
        finally:
            for session in sessions:
                catalog=getattr(session,'catalog',None)
                if catalog:
                    try:
                        if getattr(catalog,'preparation',None):catalog.preparation.close()
                    finally:
                        if hasattr(catalog.records,'close'):catalog.records.close()
                base=getattr(session,'prepared',None)
                if base:base.close()
            if prepared:prepared.close()
            open_catalog_fds=[]
            for fd in Path('/proc/self/fd').iterdir():
                try:
                    target=os.readlink(fd)
                    if target.endswith('.prepared'):open_catalog_fds.append(target)
                except FileNotFoundError:pass
            save(output/(label+'-catalog-cleanup.json'),dict(open_artifact_fds=open_catalog_fds))
            if monitor:save(output/(label+'-cgroup.json'),monitor.close())
    return result


def main():
    p=argparse.ArgumentParser()
    arguments(p)
    p.add_argument('--output',type=Path,required=True);p.add_argument('--stage',default='smoke')
    p.add_argument('--rounds',type=int,default=1);p.add_argument('--profile',default='basic')
    p.add_argument('--round-offset',type=int,default=0)
    p.add_argument('--offline-catalog',type=Path)
    p.add_argument('--input-fixture',type=Path)
    p.add_argument('--io-trace', action='store_true')
    p.add_argument('--cache-pages', action='store_true')
    p.add_argument('--rollout-count', type=int, choices=[4,7], default=7)
    p.add_argument('--agent-task',choices=['xarray-6992','sphinx-7590','prettier-6604'],default='xarray-6992')
    p.add_argument('--agent-mode',choices=['single','early','grpo','bpo','tvcache','tvcache-parallel'],default='single')
    p.add_argument('--export-fixture',action='store_true')
    p.add_argument('--reporting-order',type=int,default=9)
    p.add_argument('--systems',nargs='+',default=['native','overlaybd'])
    p.add_argument('--variant',choices=['native','overlaybd',*CANDIDATES,*FROZEN],default='native')
    p.add_argument('--sample',type=int);p.add_argument('--manifest',type=Path)
    p.add_argument('--prepared',type=Path)
    p.add_argument('--catalog-format',choices=['legacy','prepared-json','prepared-binary'],default='prepared-json')
    p.add_argument('--omit-empty',action='store_true')
    p.add_argument('--source-bindings',choices=['windows','envelope'],default='windows')
    p.add_argument('--raw',type=Path);p.add_argument('--packed',type=Path)
    p.add_argument('--detail-cache',action='store_true')
    p.add_argument('--reclaim',choices=['off','stage','budget','inference'],default='off')
    p.add_argument('--min-native-bytes',type=int,default=65536)
    p.add_argument('--compact',choices=['on','off'],default='on')
    p.add_argument('--stagger-ms',type=int,default=0)
    p.add_argument('--source-policy',choices=['full','adaptive'],default='full')
    p.add_argument('--dense-hint-bytes',type=int,default=262144)
    p.add_argument('--hint-cache',choices=['on','off'],default='on')
    p.add_argument('--descriptors',choices=['full','trained','demand'],default='trained')
    p.add_argument('--startup-profile',choices=['timing','cpu'])
    p.add_argument('--checkpoint-diagnostic',action='store_true')
    p.add_argument('--prefault-group-check',action='store_true')
    p.add_argument('--tool-diagnostic',action='store_true')
    p.add_argument('--cpu-profile',action='store_true')
    p.add_argument('--cpu-counters',action='store_true')
    p.add_argument('--read-reuse-probe',action='store_true')
    p.add_argument('--prepare-mode',choices=['off','record','sync','idle','runtime','combined'],default='off')
    p.add_argument('--idle-seconds',type=float,default=0)
    p.add_argument('--early-arrival-ms',type=float)
    p.add_argument('--no-final-fanout',action='store_true')
    p.add_argument('--readonly-tools',action='store_true')
    p.add_argument('--suffix-pressure',choices=['normal','io'],default='normal')
    p.add_argument('--fanout-pipeline',choices=['auto','legacy'],default='auto')
    p.add_argument('--ram-writeback',choices=['on','off'],default='on')
    p.add_argument('--catalog-retirement',choices=['auto','query'],default='auto')
    p.add_argument('--catalog-restore',choices=['independent','reuse'],default='independent')
    args=p.parse_args()
    args.requested_ram_writeback=args.ram_writeback
    if args.variant.startswith('prep-'):args.prepare_mode=args.variant[5:]
    if args.checkpoint_diagnostic:os.environ['IDAX_QMP_TRACE']='1'
    if args.stage=='train':args.detail_cache=True
    args.output.mkdir(parents=True,exist_ok=True)
    group=Path('/sys/fs/cgroup')
    if not (group/'cgroup.controllers').exists():run('mount','-t','cgroup2','none',group)
    (group/'cgroup.subtree_control').write_text('+memory +io')
    args.baseline=ROOT/'build/agentenv-durable-target/release/uvm-ublk-daemon';args.direct_io=True
    args.file_thp=True;args.expedited_rcu=True;args.aperture_bytes=32<<30
    if args.variant in FROZEN:
        frozen=ROOT/FROZEN[args.variant]
        args.kernel_path=frozen/f'build/kernel-{args.profile}/arch/x86/boot/bzImage'
        args.qemu_path=frozen/'build/qemu/qemu-system-x86_64'
        args.native_binary=frozen/'target/release/idax-overlaybd'
        args.prefault_fd=True
    args.vcpu_cpus=[0,2,4,6];args.control_cpus=list(range(16,24));args.backend_cpus=list(range(16,24))
    if args.stage.startswith('lightweight-k2-') or args.stage=='lightweight-k3':args.vcpu_cpus=[0,1]
    work=Path(tempfile.mkdtemp(prefix='demand-',dir=ROOT/'runtime'))
    try:
        if args.sample:
            sample(work/'sample',args.output,args.raw,args.packed,None,
                'native' if args.variant in ('native',*CANDIDATES,*FROZEN) else args.variant,args.sample,args)
            return
        if args.input_fixture:
            raw,packed=args.input_fixture/'base.ext4',args.input_fixture/'packed'
        elif args.stage in ('app','profile','app-branch','train','trajectory-a','agent-replay'):
            fixture=ROOT/'build/sparse-agent-fixtures'/(args.agent_task if args.stage=='agent-replay' else 'xarray-6992')
            raw,packed=fixture/'base.ext4',fixture/'packed'
        else:raw,packed=prepare(work,combined=args.stage=='startup-read',lifecycle=args.stage in ('startup-lifecycle','rollout','trajectory-b','trajectory-large'),write_bench=args.stage=='write-regression',range_fixture=args.stage=='lightweight-k1',small_fixture=args.stage.startswith('lightweight-k2-'))
        existing_manifest=packed.parent/'base-manifest.json'
        existing_catalog=packed.parent/'base.prepared'
        if args.offline_catalog:
            if args.stage not in ('trajectory-a','agent-replay'):raise ValueError('offline fixture reuse requires an application image')
            existing_manifest=args.offline_catalog/'base-manifest.json'
            existing_catalog=args.offline_catalog/'base.prepared'
        if existing_manifest.exists():
            layouts=json.loads(existing_manifest.read_text())
        else:
            prep=Session(work/'prepare',raw,packed,'overlaybd',args)
            try:
                prep.call('freeze')
                heat_path=packed.parent/'heat.json'
                heat=json.loads(heat_path.read_text()) if heat_path.exists() else {}
                if args.stage in ('startup-lifecycle','rollout','trajectory-b','trajectory-large'):heat={'trained-small':[dict(logical=0,length=4096)]}
                layouts=prep.call('catalog-layouts',heat=heat,**({} if args.stage in ('app','profile','app-branch','train','trajectory-a','agent-replay') else dict(files=['shared','chain','small']+(['sparse'] if args.stage=='startup-read' else [])+(['ordinary','trained-small','replacement','absent-source','short-replay','tail-source','tiny-source','far-tail-source','large-tail-source'] if args.stage in ('startup-lifecycle','rollout','trajectory-b','trajectory-large') else []))))
                if args.stage=='write-regression':
                    from checkpoint_write import CASES
                    layouts['files'].extend(prep.call('catalog-layouts',files=[r['file'] for r in CASES])['files'])
                if args.stage=='lightweight-k1':
                    layouts['files'].extend(prep.call('catalog-layouts',files=['lightweight-k1/'+str(n) for n in range(10000)])['files'])
                if args.stage.startswith('lightweight-k2-'):
                    from lightweight_fixture import paths
                    layouts['files'].extend(prep.call('catalog-layouts',files=paths())['files'])
                print('offline manifest files',len(layouts['files']),flush=True)
                prep.call('thaw');prep.stop()
            except BaseException:
                if prep.guest and prep.guest.vm.log.exists():shutil.copyfile(prep.guest.vm.log,args.output/'prepare-error-vm.log')
                raise
            finally:prep.close()
        if args.stage.startswith('lightweight-k2-'):
            from lightweight_fixture import relocate
            save(args.output/'small-inputs.json',relocate(raw,packed,layouts['files'],args.stage[-2]=='s'))
        if args.detail_cache:
            backend=Native(work/'source-map',packed,image_bytes=raw.stat().st_size,direct_io=True,block_index=False)
            try:layouts['sources']=source_manifest(backend,raw.stat().st_size)
            finally:backend.close()
        if args.stage=='startup-read':
            from startup_read import validate_inputs
            save(args.output/'read-inputs.json',validate_inputs(layouts['files']))
        manifest=work/'base-manifest.json';save(manifest,layouts);shutil.copy2(manifest,args.output/manifest.name)
        minimums=assignments(args.system_min_native_bytes,integer=True)
        if set(minimums)-set(args.systems):raise ValueError('sharing policy for an unselected system')
        prepared=work/'base.prepared';catalogs={}
        def tail_mode(variant):
            root=ROOT/FROZEN[variant] if variant in FROZEN else ROOT
            path=root/'linux/qemu/lightweight-features.json'
            flags=json.loads(path.read_text()) if path.exists() else {}
            return flags.get('tail_read',False),flags.get('tail_full_page_files',False)
        for minimum,(tail,full_page) in sorted({(minimums.get(v,args.min_native_bytes),tail_mode(v)) for v in args.systems
                                    if v in ('native',*CANDIDATES,*FROZEN)}):
            import copy
            from prepared_catalog import compile_catalog,policy
            selected=copy.copy(args);selected.min_native_bytes=minimum;selected.tail_read=tail
            selected.tail_full_page_files=full_page
            suffix=('-tail-full-page' if full_page else '-tail') if tail else ''
            artifact=work/(f'base-{minimum}{suffix}.prepared' if minimums else f'base{suffix}.prepared')
            offline_name=f'offline-preparation-{minimum}{suffix}.json' if minimums else f'offline-preparation{suffix}.json'
            candidate=(args.offline_catalog/f'base-{minimum}{suffix}.prepared') if args.offline_catalog else existing_catalog.with_name(f'base{suffix}.prepared') if tail else existing_catalog
            if not candidate.exists() and not tail:candidate=existing_catalog
            if candidate.exists():
                from prepared_catalog import PreparedCatalog
                base=PreparedCatalog(candidate,policy(selected),raw.stat().st_size)
                base.close()
                shutil.copy2(candidate,artifact)
                offline=dict(reused=True,source=str(candidate),bytes=artifact.stat().st_size)
            else:
                backend=Native(work/f'catalog-compiler-{minimum}{suffix}',packed,image_bytes=raw.stat().st_size,direct_io=True,block_index=False)
                try:
                    offline=compile_catalog(artifact,backend,layouts['files'],raw.stat().st_size,
                        [row['file'] for row in json.loads((backend.directory/'image.json').read_text())['lowers']],
                        policy(selected),omit_empty=args.omit_empty,raw=raw)
                finally:backend.close()
            save(args.output/offline_name,offline)
            shutil.copy2(artifact,args.output/artifact.name)
            catalogs[(minimum,(tail,full_page))]=artifact
        if catalogs:prepared=next(iter(catalogs.values()))
        if BLOCK_INDEX_ENABLED or any(json.loads((ROOT/FROZEN[v]/'linux/qemu/lightweight-features.json').read_text()).get('block_index',False)
               for v in args.systems if v in FROZEN and (ROOT/FROZEN[v]/'linux/qemu/lightweight-features.json').exists()):
            block_path=work/'base.block.json'
            if not block_path.exists():
                backend=Native(work/'block-compiler',packed,image_bytes=raw.stat().st_size,direct_io=True,block_index=False)
                try:save(args.output/'offline-block-index.json',backend.call('compile-block-index',path=str(block_path)))
                finally:backend.close()
            os.environ['IDAX_BLOCK_ROOT']=str(block_path)
        if args.export_fixture:
            from checkpoint_fixture import export_fixture
            export_fixture(raw,packed,manifest,prepared,args.output/'fixture',args.stage)
        del layouts
        def writeback_state():
            return {line.split(':')[0]:int(line.split()[1])*1024
                for line in Path('/proc/meminfo').read_text().splitlines()
                if line.startswith(('Dirty:','Writeback:'))}
        dirty_before=writeback_state();setup_sync=time.perf_counter_ns();os.sync()
        save(args.output/'input-preparation.json',dict(sync_ns=time.perf_counter_ns()-setup_sync,
            before=dirty_before,after=writeback_state(),fixture=str(args.input_fixture) if args.input_fixture else None,
            raw=str(raw),packed=str(packed)))
        for n in range(args.rounds):
            n+=args.round_offset
            systems=args.systems
            order=systems[-n%len(systems):]+systems[:-n%len(systems)] if n%len(systems) else systems
            for variant in order:
                minimum=minimums.get(variant,args.min_native_bytes)
                artifact=catalogs.get((minimum,tail_mode(variant)),prepared)
                command=[sys.executable,__file__,'--output',args.output,'--stage',args.stage,
                    '--profile',args.profile,'--reporting-order',args.reporting_order,'--variant',variant,
                    '--min-native-bytes',str(minimum),'--compact',args.compact,'--stagger-ms',str(args.stagger_ms),'--source-policy',args.source_policy,'--dense-hint-bytes',str(args.dense_hint_bytes),'--hint-cache',args.hint_cache,'--descriptors',args.descriptors,'--reclaim',args.reclaim,'--sample',n+1,'--manifest',manifest,'--prepared',artifact,'--catalog-format',args.catalog_format,'--source-bindings',args.source_bindings,'--raw',raw,'--packed',packed]
                command.extend(forward(args))
                if args.detail_cache:command.append('--detail-cache')
                if args.checkpoint_diagnostic:command.append('--checkpoint-diagnostic')
                if args.prefault_group_check:command.append('--prefault-group-check')
                if args.tool_diagnostic:command.append('--tool-diagnostic')
                if args.cpu_profile:command.append('--cpu-profile')
                if args.cpu_counters:command.append('--cpu-counters')
                if args.read_reuse_probe:command.append('--read-reuse-probe')
                command.extend(['--prepare-mode',args.prepare_mode,'--idle-seconds',str(args.idle_seconds)])
                command.extend(['--suffix-pressure',args.suffix_pressure])
                command.extend(['--fanout-pipeline',args.fanout_pipeline])
                command.extend(['--ram-writeback',args.ram_writeback])
                command.extend(['--catalog-retirement',args.catalog_retirement])
                command.extend(['--catalog-restore',args.catalog_restore])
                command.extend(['--agent-task',args.agent_task,'--agent-mode',args.agent_mode])
                command.extend(['--rollout-count',str(args.rollout_count)])
                if args.io_trace:command.append('--io-trace')
                if args.cache_pages:command.append('--cache-pages')
                if args.early_arrival_ms is not None:command.extend(['--early-arrival-ms',str(args.early_arrival_ms)])
                if args.no_final_fanout:command.append('--no-final-fanout')
                if args.readonly_tools:command.append('--readonly-tools')
                if args.startup_profile:command.extend(['--startup-profile',args.startup_profile])
                run(*command)
                print(args.stage,n+1,variant,'complete',flush=True)
    finally:
        run('sudo','-n','rm','-rf','--',work)

if __name__=='__main__':main()
