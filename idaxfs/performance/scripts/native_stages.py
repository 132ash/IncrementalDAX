#!/usr/bin/env python3
"""P3/P4 paired checkpoint, memory, lifecycle and frozen Prettier workloads."""
import argparse
import csv
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from native_e1 import ROOT, Guest, Native, OverlayBD, run, save
from native_e2 import check_kernel, close_runtime
from metrics import daemon_pid
sys.path.insert(0, os.environ.get('IDAX_CONTROL_ROOT', str(ROOT / 'linux/qemu')))
from native import NativeBindings

SOURCE = 'repo/src/language-js/needs-parens.js'


def prepare(work, application=False, combined=False, lifecycle=False, write_bench=False, range_fixture=False, small_fixture=False):
    if application:
        from prepare import prepare as app_prepare
        app_prepare('prettier', ROOT/'build/prettier-6604/testbed', work/'inputs',
            ROOT/'target/release', normalize=False, workers=1)
        (work/'inputs/packed/base.data').chmod(0o444)
        return work/'inputs/base.ext4', work/'inputs/packed'
    tree = work/'tree'
    (tree/Path(SOURCE).parent).mkdir(parents=True)
    shutil.copyfile(ROOT/'performance/fixtures/prettier/original-source', tree/SOURCE)
    if range_fixture:
        directory=tree/'lightweight-k1';directory.mkdir()
        for n in range(10000):(directory/str(n)).write_bytes(b'Q'*4096)
    if small_fixture:
        from lightweight_fixture import create
        create(tree)
    if lifecycle:
        (tree/'absent-source').write_bytes(b'Q')
        (tree/'short-replay').write_bytes(b'V'*((64<<10)+17))
        (tree/'tail-source').write_bytes(b'Q'*8193)
        (tree/'tiny-source').write_bytes(b'Q'*511)
        (tree/'far-tail-source').write_bytes(b'Q'*((320<<10)+17))
        (tree/'large-tail-source').write_bytes(b'Q'*((512<<10)+17))
    from checkpoint_write import CASES
    for name, size in [('shared', 256 << 20), ('chain', 32 << 20), ('small', 4 << 20)]+([('sparse',256<<20)] if combined else [])+([('ordinary',16<<10),('trained-small',16<<10),('replacement',1<<20)] if lifecycle else [])+([(r['file'],r['size']) for r in CASES] if write_bench else []):
        with (tree/name).open('wb') as stream:
            for offset in range(0,size,1<<20):
                stream.write(b'Q'*min(1<<20,size-offset))
    raw = work/'base.ext4'
    with raw.open('wb') as stream:
        stream.truncate(1 << 30)
    run('mkfs.ext4', '-q', '-F', '-b', '4096', '-E', 'lazy_itable_init=0,lazy_journal_init=0', '-d', tree, raw)
    packed = work/'packed'
    run(ROOT/'target/release/comparison-overlaybd-fixture', 'pack', raw, packed)
    (packed/'base.data').chmod(0o444)
    shutil.rmtree(tree)
    return raw, packed


def durable(path, value):
    pending = path.with_suffix('.pending')
    with pending.open('w') as stream:
        json.dump(value, stream)
        stream.flush()
        os.fsync(stream.fileno())
    pending.replace(path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def cold_fixture(packed):
    # Each completed sample has released its mappings. Remove fixture creation
    # residency so deployment accounting includes pages the workload used.
    from prepare import cached_bytes
    path = packed/'base.data'
    block_path=os.environ.get('IDAX_BLOCK_ROOT')
    if block_path:
        index=json.loads(Path(block_path).read_text())
        for resource in [Path(block_path),*(Path(r['path']) for r in index['nodes'] if r)]:
            with resource.open('rb') as stream:
                os.posix_fadvise(stream.fileno(),0,0,os.POSIX_FADV_DONTNEED)
    with path.open('rb') as stream:
        os.fsync(stream.fileno())
        os.posix_fadvise(stream.fileno(),0,0,os.POSIX_FADV_DONTNEED)
    remaining = cached_bytes(path)
    if remaining:
        raise RuntimeError(dict(fixture_cache_not_evicted=remaining))
    return dict(resident_bytes=remaining)


class Session:
    def __init__(self, work, raw, packed, system, args, snapshot=None):
        self.work, self.system, self.packed = work, system, packed
        self.diagnostic = getattr(args,'diagnostic',False)
        self.trace_freeze = self.diagnostic and args.stage == 'e3'
        self.catalog_retirement_fast=getattr(args,'catalog_retirement','query')=='auto'
        self.verify_retirement=args.stage in ('smoke','startup-lifecycle','checkpoint-faults','rollout')
        self.backend = self.guest = None
        self.snapshots = []
        work.mkdir()
        try:
            baseline_source = packed
            if snapshot and system != 'native':
                baseline_source = work/'source'
                baseline_source.mkdir()
                shutil.copyfile(snapshot, baseline_source/'image.json')
            self.backend = Native(work/'active', packed, snapshot=snapshot, image_bytes=raw.stat().st_size, binary=getattr(args,'native_binary',None),
                cpu_affinity=getattr(args,'backend_cpus',None),direct_io=getattr(args,'direct_io',False)) if system == 'native' else OverlayBD(
                work, raw, packed=baseline_source, binary=args.baseline, io_engine=2 if getattr(args,'direct_io',False) else 0, cpu_affinity=getattr(args,'backend_cpus',[10,12]))
            if system != 'native':
                run('sudo','-n','chown',os.getuid(),work/'active')
            self.guest = Guest(work/'vm', self.backend.device, profile=args.profile,
                script='native_checkpoint_guest.py', shared_device=system=='native', reporting=True,
                external_sources=args.stage in ('vm','branch','app-branch','rollout','startup-lifecycle','checkpoint-faults','trajectory-a','trajectory-b','trajectory-large','agent-replay'), reporting_order=getattr(args,'reporting_order',9),
                io_threads=getattr(args,'io_threads',0),mount_options=getattr(args,'mount_options','noatime'),
                expedited_rcu=getattr(args,'expedited_rcu',False),disable_thp=getattr(args,'disable_thp',False),
                qemu_path=getattr(args,'qemu_path',None),kernel_path=getattr(args,'kernel_path',None),
                prefault_fd=getattr(args,'prefault_fd',None),
                mapping_enabled=getattr(args,'mapping_enabled',True),file_thp=getattr(args,'file_thp',False),
                aperture_bytes=getattr(args,'aperture_bytes',None),
                vcpu_cpus=getattr(args,'vcpu_cpus',None),control_cpus=getattr(args,'control_cpus',None))
            self.guest.memory_writeback=getattr(args,'ram_writeback','off')=='on'
            self.bindings = NativeBindings(self.backend, self.guest) if system=='native' else None
        except BaseException:
            self.close()
            raise

    def call(self, op, **kwargs):
        return self.guest.call(op, **kwargs)

    def initial(self, names):
        start = time.perf_counter_ns()
        result = {}
        # Small files retain ordinary cache through checkpoint. Their source
        # descriptor subsection would cost more than the file pages it shares.
        if self.bindings and names != [SOURCE]:
            self.call('freeze')
            try:
                result = self.bindings.install(names)
            finally:
                self.call('thaw')
        return dict(elapsed_ns=time.perf_counter_ns()-start, **result)

    def checkpoint(self, names, generation, fanout=False, hold_frozen=False):
        before = self.backend.call('metrics') if self.diagnostic and self.system=='native' else None
        if self.trace_freeze:
            self.call('trace-freeze',enabled=True)
        start = time.perf_counter_ns()
        frozen = self.call('freeze')
        after_freeze = time.perf_counter_ns()
        success=backend_started=backend_complete=retirement_proven=False
        thaw=dict(elapsed_ns=0)
        boundary=getattr(self,'checkpoint_boundary',lambda name:None)
        try:
            boundary('after-freeze')
            backend_started=True
            if self.system == 'native':
                config = json.loads((self.backend.directory/'image.json').read_text())
                metadata_before = Path(config['upper']['data']).stat()
                result = self.backend.call('checkpoint')
                after = Path(result['sealed_data']).stat()
                assert metadata_before.st_ino == after.st_ino
                result['inode_preserved'] = True
                snapshot = Path(result['snapshot_config'])
            else:
                result = self.backend.checkpoint(generation)
                sealed = self.work/f'sealed-{generation}.data'
                self.snapshots.append(sealed)
                for p in [sealed, *(self.work/'active').rglob('*')]:
                    if p.is_file():
                        with p.open('rb') as stream:
                            os.fsync(stream.fileno())
                snapshot = self.work/f'snapshot-{generation}.json'
                durable(snapshot, dict(lowers=[dict(file=str(self.packed/'base.data'))] +
                    [dict(file=str(p)) for p in self.snapshots], upper={}))
                live = json.loads(snapshot.read_text())
                live['upper'] = dict(mode='logStructured', data=str(self.work/'active/upper.data'),
                    index=str(self.work/'active/upper.index'))
                durable(self.work/'active/image.json',live)
            durable_at = time.perf_counter_ns()
            backend_complete=True
            boundary('after-seal')
            if getattr(self,'catalog',None):
                handoff = dict(catalog=self.catalog.checkpoint_update())
                if fanout: handoff['fanout'] = self.catalog.handoff()
            else:
                handoff = self.bindings.install(names, handoff=True) if self.bindings else {}
            boundary('after-catalog')
            if getattr(self,'catalog_retirement_fast',False) and getattr(self,'catalog',None):
                prove=getattr(self.catalog,'all_bindings_referenced',None)
                retirement_proven=bool(prove and prove())
            success=True
        except BaseException:
            if backend_started and not backend_complete:
                self.checkpoint_broken=True
                self.guest.vm.qmp.execute('stop')
            raise
        finally:
            if not getattr(self,'checkpoint_broken',False) and not (success and hold_frozen):
                thaw = self.call('thaw')
        finish = time.perf_counter_ns()
        trace = self.call('trace-freeze',enabled=False)['trace'] if self.trace_freeze else None
        metrics = {k:v-before[k] for k,v in self.backend.call('metrics').items()} if before else None
        return dict(pause_ns=finish-start, durable_ns=durable_at-start,
            freeze_ns=after_freeze-start, freeze_guest_ns=frozen['elapsed_ns'],
            backend_ns=durable_at-after_freeze, handoff=handoff,
            thaw_guest_ns=thaw['elapsed_ns'], snapshot=str(snapshot), native=result, backend_metrics=metrics,
            freeze_trace=trace,held_frozen=success and hold_frozen,retirement_proven=retirement_proven)

    def stop(self):
        result = self.call('stop',native_stats=getattr(self.guest,'mapping_enabled',False),
                           retire_timeout=getattr(self,'retire_timeout',10))
        self.guest.vm.wait('CMP_GUEST_PASS')
        check_kernel(self.guest)
        if self.guest.lightweight_features.get('retained_hints'):
            self.bindings.reclaim()
            result['host_mapping'] = self.guest.vm.qmp.execute('x-idax-query-mapping')
            assert result['host_mapping']['hint-ranges'] == 0, result['host_mapping']
            assert result['host_mapping']['hint-metadata-bytes'] == 0, result['host_mapping']
            assert result['host_mapping']['hint-errors'] == 0, result['host_mapping']
            assert result['host_mapping']['hint-readahead-errors'] == 0, result['host_mapping']
        return result

    def close(self):
        if self.guest:
            self.guest.close()
        if self.backend:
            self.backend.close()


def observe(sessions, output, name, file, before_sample=None):
    # Both systems use the same virtio free-page reporter; its 2 s worker delay
    # is outside operation timing, and remains visible in the configuration.
    time.sleep(3)
    guest = [s.call('observe', file=file) for s in sessions]
    bindings = []
    for s in sessions:
        if s.bindings:
            s.bindings.reclaim()
            bindings.append(s.guest.vm.qmp.execute('x-query-idax'))
    processes, backing = [], set()
    for s in sessions:
        processes.append(dict(pid=s.guest.vm.process.pid, role='qemu'))
        processes.append(dict(pid=s.backend.pid if s.system=='native' else
            daemon_pid(s.backend.process.pid, 'uvm-ublk-daemon'), role='backend'))
        backing.add(str(s.packed/'base.data'))
        backing.update(str(p) for p in s.packed.parent.glob('*.nodes'))
        if os.environ.get('IDAX_BLOCK_ROOT'):
            index=json.loads(Path(os.environ['IDAX_BLOCK_ROOT']).read_text())
            backing.update(r['path'] for r in index['nodes'] if r)
        if getattr(s,'catalog_input_path',None):backing.add(str(s.catalog_input_path))
        for p in s.work.rglob('*'):
            if p.is_file() and p.suffix in ('.data', '.index', '.nodes'):
                backing.add(str(p))
    request = output/f'{name}-request.json'
    save(request, dict(processes=processes, backing=sorted(backing), controller_pid=os.getpid(),
        backing_roots=[str(s.work) for s in sessions],compare_source_offsets='all_pairs' if len(sessions)>1 else None))
    if before_sample:before_sample()
    result = json.loads(run('sh', '-c', 'echo $$ > /sys/fs/cgroup/cgroup.procs; exec python3 "$@"', 'observer', ROOT/'performance/scripts/memory.py', request,
        capture_output=True, text=True).stdout)
    request.unlink()
    result.update(guest=guest, bindings=bindings)
    result['retained_hint_metadata'] = [s.guest.vm.qmp.execute('x-idax-query-mapping')
        for s in sessions if s.guest.lightweight_features.get('retained_hints')]
    result['retained_hint_metadata_bytes'] = sum(
        m['hint-metadata-bytes'] for m in result['retained_hint_metadata'])
    result['tasks'] = [dict(pid=p['pid'],role=p['role'],
        count=len(list(Path(f'/proc/{p["pid"]}/task').iterdir())),
        thp_enabled=next(line.split(':',1)[1].strip() for line in Path(f'/proc/{p["pid"]}/status').read_text().splitlines()
            if line.startswith('THP_enabled:'))) for p in processes]
    save(output/f'{name}-memory.json', result)
    return result


def e3_first(session):
    start = time.perf_counter_ns()
    preparation = session.initial([SOURCE])
    first = session.call('read-edit', edit=1)
    first_total = time.perf_counter_ns()-start
    repeat = session.call('read-edit', edit=0)
    return dict(preparation=preparation, first=first, first_total_ns=first_total, repeat=repeat)


def e3(session):
    start = time.perf_counter_ns()
    preparation = session.initial([SOURCE])
    first = session.call('read-edit', edit=1, sync=False)
    cp1 = session.checkpoint([SOURCE], 1)
    second = session.call('read-edit', edit=2, sync=False)
    cp2 = session.checkpoint([SOURCE], 2)
    revisit = session.call('read', file=SOURCE)
    total = time.perf_counter_ns()-start
    sync = session.call('fsync')
    return dict(continuous_preparation=preparation, continuous_first=first,
        checkpoints=[cp1,cp2], second=second, revisit=revisit, total_ns=total, immediate_fsync=sync,
        final_content=session.call('content')['content'])


def verify_snapshots(session, result, stage):
    original = (ROOT/'performance/fixtures/prettier/original-source').read_bytes()
    old = b'parent.type !== "TSArrayType"'
    edited = original.replace(old, old+b' &&\n        parent.type !== "TSIndexedAccessType"')
    expected = [edited, edited+b'\n// native generation two\n'] if stage=='e3' else [edited, edited]
    actual_live = result.pop('final_content').encode()
    assert actual_live == expected[-1], (stage,'live content')
    result['live_content_verified_bytes'] = len(actual_live)
    rows = []
    for n,(checkpoint, content) in enumerate(zip(result['checkpoints'],expected)):
        directory = session.work/f'v{n}'
        backend = Native(directory,session.packed,snapshot=checkpoint['snapshot'])
        try:
            actual = run('sudo','-n','debugfs','-R','cat '+SOURCE,backend.device,
                capture_output=True).stdout
            assert actual == content, (stage,n,len(actual),len(content))
            rows.append(dict(generation=n+1,verified_bytes=len(actual),byte_equal=True))
        finally:
            backend.close()
            run('sudo','-n','rm','-rf','--',directory)
    return rows


def e6(session, inputs):
    spec = json.loads((inputs/'workload.json').read_text())
    oracle = json.loads((inputs/'expected/0.json').read_text())
    tools = '/host/' + str((inputs/'tools').relative_to(ROOT))
    start = time.perf_counter_ns()
    preparation = session.initial([SOURCE])
    browse = session.call('tools', steps=spec['browse'], tools=tools)
    turns, checkpoints, revisits = [], [], []
    for generation, turn in enumerate(spec['turns'], 1):
        turns.append(session.call('tools', steps=turn['steps'], tools=tools))
        checkpoints.append(session.checkpoint([SOURCE], generation))
        revisits.append(session.call('tools', steps=[dict(name='revisit', command=turn['revisit'])], tools=tools))
    total = time.perf_counter_ns()-start
    assert browse.pop('outputs') == oracle['browse']
    for actual, expected in zip(turns, oracle['turns']):
        assert actual.pop('outputs') == expected['outputs']
    for row in revisits:
        row.pop('outputs')
    return dict(preparation=preparation, browse=browse, turns=turns, checkpoints=checkpoints,
        revisits=revisits, total_ns=total, tools_ns=sum(r['command_ns'] for r in [browse,*turns,*revisits]),
        final_content=session.call('content')['content'])


def run_one(work, output, raw, packed, system, pair, args):
    sessions = []
    label = f'{args.stage}-{pair}-{system}'
    try:
        for n in range(4 if args.stage=='e4' else 1):
            sessions.append(Session(work/f'vm{n}', raw, packed, system, args))
        s = sessions[0]
        if args.diagnostic and system=='native':
            s.call('profile', enabled=True)
        if args.stage in ('e3','e6'):
            if args.stage == 'e3':
                result = e3_first(s)
                s.stop()
                s.close()
                sessions.remove(s)
                run('sudo','-n','rm','-rf','--',s.work)
                s = Session(work/'c',raw,packed,system,args)
                sessions.append(s)
                result.update(e3(s))
            else:
                result = e6(s, raw.parent)
            result['snapshot_verification'] = verify_snapshots(s, result, args.stage)
            if args.stage=='e6':
                result['memory'] = observe(sessions, output, label+'-final', SOURCE)['expanded_physical_union_bytes']
        elif args.stage=='pins':
            s.initial(['small'])
            s.call('read',file='small',mmap=True)
            s.call('write',file='small',bytes=4<<20,byte=82)
            pinned = s.call('pin',file='small')
            checkpoint = s.checkpoint(['small'],1)
            state = s.call('observe',file='small')
            if system=='native':
                assert state['cache'] == dict(shared_pages=1023,private_pages=1),state
            result = dict(pinned=pinned,checkpoint=checkpoint,state=state,
                released=s.call('unpin',file='small'))
        elif args.stage=='scale':
            cases = []
            for generation,(name,size) in enumerate([('small',4<<20),('shared',256<<20)],1):
                preparation = s.initial([name])
                read = s.call('read',file=name,mmap=True)
                write = s.call('write',file=name,bytes=size,byte=82)
                checkpoint = s.checkpoint([name],generation)
                revisit = s.call('read',file=name,mmap=True)
                sync = s.call('fsync',file=name)
                s.call('verify',file=name,changed=size,byte=82)
                cases.append(dict(file=name,bytes=size,preparation=preparation,read=read,
                    write=write,checkpoint=checkpoint,revisit=revisit,immediate_fsync=sync,
                    state=s.call('observe',file=name)))
            result = dict(cases=cases)
        elif args.stage=='e4':
            for s in sessions:
                s.initial(['shared'])
                s.call('read', file='shared', mmap=True)
            read = observe(sessions, output, label+'-read', 'shared')
            for n,s in enumerate(sessions):
                s.call('write', file='shared', bytes=4<<20, byte=82+n)
            active = observe(sessions, output, label+'-active', 'shared')
            checkpoints = [s.checkpoint(['shared'], 1) for s in sessions]
            for s in sessions:
                s.call('read', file='shared', mmap=True)
            sealed = observe(sessions, output, label+'-sealed', 'shared')
            for n,s in enumerate(sessions):
                s.call('verify', file='shared', changed=4<<20, byte=82+n)
            result = dict(read=read['expanded_physical_union_bytes'], active=active['expanded_physical_union_bytes'],
                sealed=sealed['expanded_physical_union_bytes'], shared_bytes=sealed['qemu_shared_backing_bytes'],
                checkpoints=checkpoints)
        else:
            s.initial(['chain'])
            s.call('read', file='chain', mmap=True)
            generations, memory = [], {}
            consumer = None
            for generation in range(1,17):
                if consumer:
                    consumer.stop()
                    consumer.close()
                    sessions.remove(consumer)
                    run('sudo','-n','rm','-rf','--',consumer.work)
                consumer = Session(work/f'c{generation}', raw, packed, system, args,
                    snapshot=generations[-1]['checkpoint']['snapshot'] if generations else None)
                sessions.append(consumer)
                consumer.initial(['chain'])
                consumer.call('read', file='chain', mmap=True)
                write = s.call('write', file='chain', bytes=4<<20, byte=81+generation)
                checkpoint = s.checkpoint(['chain'], generation)
                revisit = s.call('read', file='chain', mmap=True)
                generations.append(dict(generation=generation, write=write, checkpoint=checkpoint, revisit=revisit))
                if generation in (1,2,8,16):
                    memory[generation] = observe(sessions, output, label+f'-g{generation}', 'chain')['expanded_physical_union_bytes']
                # Snapshot configurations for the two active versions remain;
                # historical layers still needed by the native index stay live.
                if generation > 2:
                    Path(generations[generation-3]['checkpoint']['snapshot']).unlink()
            s.call('verify', file='chain', changed=4<<20, byte=97)
            consumer.call('verify', file='chain', changed=4<<20, byte=96)
            result = dict(generations=generations, memory=memory)
        for n,checkpoint in enumerate(result.get('checkpoints',[]),1):
            trace = checkpoint.pop('freeze_trace',None)
            if trace:
                (output/f'{label}-cp{n}-freeze.trace').write_text(trace)
        result.update(pair=pair, system=system, stage=args.stage)
        result['stopped'] = [s.stop() for s in sessions]
        save(output/f'{label}.json', result)
        return result
    finally:
        close_runtime(work, output, label, [s.guest for s in sessions], [s.backend for s in sessions])


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--stage', choices=['e3','e4','e5','e6','scale','pins'], required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--baseline', type=Path, default=ROOT/'build/agentenv-durable-target/release/uvm-ublk-daemon')
    p.add_argument('--rounds', type=int, choices=[1,3,5], default=3)
    p.add_argument('--profile', choices=['basic','kasan'], default='basic')
    p.add_argument('--native-only', action='store_true')
    p.add_argument('--diagnostic', action='store_true')
    p.add_argument('--supplement', type=int, choices=[2], help='append two alternating pairs to an existing three-pair result')
    p.add_argument('--reporting-order', type=int, choices=[0,9], default=9)
    p.add_argument('--io-threads', type=int, choices=[0,4], default=0,
        help='QEMU main-loop blocking worker limit; zero uses QEMU default')
    p.add_argument('--mount-options',default='noatime')
    p.add_argument('--expedited-rcu',action='store_true')
    p.add_argument('--disable-thp',action='store_true',help='disable THP only in worker QEMU processes')
    args = p.parse_args()
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=bool(args.supplement))
    ksm = Path('/sys/kernel/mm/ksm/run').read_text().strip()
    rows = json.loads((args.output/'samples.json').read_text()) if args.supplement else []
    first_pair = max((r['pair'] for r in rows),default=0)+1
    if args.supplement and (first_pair != 4 or len(rows) != 6):
        raise ValueError('supplement requires three completed pairs')
    total = first_pair+args.supplement-1 if args.supplement else args.rounds
    configuration = dict(stage=args.stage, rounds=total, profile=args.profile,
        vcpus=4, ram_mib=3072, filesystem_mib=1024, vcpu_host=[2,4,6,8], backend_host=[10,12],
        emulator_host=[14,16], buffer_mib=4, queue=1, mount=args.mount_options, qemu_io_threads=args.io_threads,
        native_blocking_threads=4,expedited_rcu=args.expedited_rcu,qemu_thp=not args.disable_thp,
        governor=Path('/sys/devices/system/cpu/cpu2/cpufreq/scaling_governor').read_text().strip(),
        layer_digest=False, content_check='byte comparison outside timing', free_page_reporting=True,
        memory_settle_seconds=3, reporting_order=args.reporting_order,
        cache_initial='fresh guest after common mount syncfs; target unread; continuous cache between generations',
        host_cache='fixture evicted before each sample' if args.stage in ('e4','e5','e6') else 'fixture resident',
        source_initial='ordinary cache for 25,804 B source; immutable binding for large shared files',
        diagnostic=args.diagnostic, minimum_share_bytes=128<<10,
        completion='freeze, in-place seal, durable snapshot and image configuration, resident handoff, thaw',
        kernel=Path(ROOT/f'build/kernel-{args.profile}/release.txt').read_text().strip(),
        kernel_build=Path(ROOT/f'build/kernel-{args.profile}/include/generated/utsversion.h').read_text().strip())
    if args.supplement:
        previous = json.loads((args.output/'config.json').read_text())
        for key in ('stage','profile','host_cache','kernel','governor','mount'):
            if previous.get(key) != configuration.get(key):
                raise ValueError(f'supplement configuration changed: {key}')
        if previous.get('reporting_order',9) != args.reporting_order:
            raise ValueError('supplement page reporting order changed')
        if previous.get('qemu_io_threads',0) != args.io_threads:
            raise ValueError('supplement QEMU thread budget changed')
        if previous.get('expedited_rcu',False) != args.expedited_rcu:
            raise ValueError('supplement RCU configuration changed')
        if previous.get('qemu_thp',True) != (not args.disable_thp):
            raise ValueError('supplement QEMU THP configuration changed')
        configuration['supplement'] = dict(first_pair=first_pair,pairs=2,fixture_recreated=True)
    save(args.output/'config.json',configuration)
    work = Path(tempfile.mkdtemp(prefix='n-', dir=ROOT/'runtime'))
    try:
        run('sudo','-n','tee','/sys/kernel/mm/ksm/run',input='0\n',text=True,stdout=subprocess.DEVNULL)
        raw,packed = prepare(work, args.stage=='e6')
        if args.stage == 'e6':
            for name in ('workload.json','preparation.json'):
                shutil.copyfile(raw.parent/name,args.output/name)
        for pair in range(first_pair,total+1):
            order = ['native'] if args.native_only else (['native','overlaybd'] if pair%2 else ['overlaybd','native'])
            for system in order:
                if args.stage in ('e4','e5','e6'):
                    save(args.output/f'{args.stage}-{pair}-{system}-cache.json',cold_fixture(packed))
                runtime = work/f'{pair}-{system}'
                runtime.mkdir()
                rows.append(run_one(runtime,args.output,raw,packed,system,pair,args))
                print(f'{args.stage} pair {pair} {system} complete', flush=True)
        if not args.native_only:
            fields = ['first_total_ns','total_ns'] if args.stage=='e3' else ['total_ns','tools_ns','memory'] if args.stage=='e6' else ['read','active','sealed'] if args.stage=='e4' else []
            comparison = {}
            for field in fields:
                pairs = [(next(r[field] for r in rows if r['pair']==n and r['system']=='native'),
                    next(r[field] for r in rows if r['pair']==n and r['system']=='overlaybd')) for n in range(1,total+1)]
                ratios = [a/b for a,b in pairs]
                comparison[field] = dict(ratios=ratios, median=statistics.median(ratios),
                    native=statistics.median(a for a,b in pairs), overlaybd=statistics.median(b for a,b in pairs))
            save(args.output/'comparison.json', comparison)
    except BaseException as error:
        save(args.output/'error.json', dict(type=type(error).__name__, error=str(error)))
        raise
    finally:
        save(args.output/'samples.json', rows)
        run('sudo','-n','rm','-rf','--',work)
        run('sudo','-n','tee','/sys/kernel/mm/ksm/run',input=ksm+'\n',text=True,stdout=subprocess.DEVNULL)
        save(args.output/'cleanup.json', dict(runtime_removed=not work.exists(), ksm_restored=ksm))


if __name__ == '__main__':
    main()
