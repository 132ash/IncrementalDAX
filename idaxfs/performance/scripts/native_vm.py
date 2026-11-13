#!/usr/bin/env python3
"""Full VM save, two restores, shared PFNs and post-restore isolation."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from native_stages import ROOT, Session, prepare, cold_fixture, durable
from native_e1 import Guest, Native, OverlayBD, run, save
from native_e2 import check_kernel, close_runtime
from native_memory import save_memory, restore_memory


def sample(work, output, raw, packed, system, pair, args):
    work.mkdir()
    sessions = []
    label = f'vm-{pair}-{system}'
    try:
        parent = Session(work/'p', raw, packed, system, args)
        sessions.append(parent)
        started = time.perf_counter_ns()
        parent.initial(['shared'])
        parent.call('read', file='shared', mmap=True)
        parent.call('write', file='shared', bytes=4<<20, byte=82)
        cp = parent.checkpoint(['shared'], 1)
        parent.call('read', file='shared', mmap=True)
        file_workflow_ns = time.perf_counter_ns()-started
        started = time.perf_counter_ns()
        parent.call('unmount-host')
        # Capture the frozen filesystem's journal state as well as file data.
        parent.call('freeze')
        if system=='native':
            disk = Path(parent.backend.call('checkpoint')['snapshot_config'])
        else:
            parent.backend.checkpoint(2)
            disk = work/'disk.json'
            lowers = [packed/'base.data', parent.work/'sealed-1.data', parent.work/'sealed-2.data']
            for p in lowers:
                with p.open('rb') as stream:
                    os.fsync(stream.fileno())
            durable(disk, dict(lowers=[dict(file=str(p)) for p in lowers], upper={}))
        disk_prepare_ns = time.perf_counter_ns()-started
        time.sleep(3)
        backing = [packed/'base.data', *parent.work.rglob('*.data')]
        record = save_memory(parent.guest, work/'memory', backing)
        started = time.perf_counter_ns()
        root = work/'root.qcow2'
        run('cp','--reflink=auto',parent.work/'vm/main.qcow2',root)
        with root.open('rb') as stream:
            os.fsync(stream.fileno())
        fd = os.open(work,os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        record.update(root=str(root),filesystem_config=str(disk))
        durable(work/'memory/memory.json',record)
        root_publish_ns = time.perf_counter_ns()-started
        restores = []
        restore_setup_ns, restored_access_ns = [], []
        for n in range(2):
            started = time.perf_counter_ns()
            child = Session.__new__(Session)
            child.work, child.system, child.packed = work/f'child{n}', system, packed
            child.work.mkdir()
            child.guest = child.backend = None
            child.bindings = None
            child.snapshots = []
            sessions.append(child)
            if system=='native':
                child.backend = Native(child.work/'active', packed, snapshot=disk)
            else:
                source = child.work/'source'
                source.mkdir()
                shutil.copyfile(disk, source/'image.json')
                child.backend = OverlayBD(child.work, raw, packed=source, binary=args.baseline, cpu_affinity=[10,12])
            child.guest = Guest(child.work/'vm', child.backend.device, profile=args.profile,
                script='native_checkpoint_guest.py', shared_device=system=='native', reporting=True,
                deferred=True, root_snapshot=root, external_sources=True, reporting_order=args.reporting_order)
            restore_setup_ns.append(time.perf_counter_ns()-started)
            restores.append(restore_memory(child.guest, record))
            started = time.perf_counter_ns()
            child.call('thaw')
            child.call('read', file='shared', mmap=True)
            restored_access_ns.append(time.perf_counter_ns()-started)
            child.call('verify', file='shared', changed=4<<20, byte=82)
        parent.guest.vm.qmp.execute('cont')
        parent.call('thaw')
        request = work/'pfns.json'
        save(request, dict(processes=[dict(pid=s.guest.vm.process.pid, role='qemu') for s in sessions[1:]],
            backing=list(map(str,backing)), compare_source_offsets=True))
        pfns = json.loads(run('sudo','-n','python3',ROOT/'performance/scripts/memory.py',request,
            capture_output=True,text=True).stdout)
        if system=='native':
            assert pfns['source_offset_comparison']['equal_pfn_bytes'] >= 256<<20
            assert pfns['source_offset_comparison']['different_pfn_bytes'] == 0
        writes = []
        for n,s in enumerate(sessions):
            writes.append(s.call('write', file='shared', bytes=4<<20, byte=90+n, sync=True))
        for n,s in enumerate(sessions):
            s.call('verify', file='shared', changed=4<<20, byte=90+n)
        rejected = None
        if args.negative and system=='native':
            bad_backend = Native(work/'bad',packed,snapshot=disk)
            bad = None
            try:
                bad = Guest(work/'badvm',bad_backend.device,profile=args.profile,
                    script='native_checkpoint_guest.py',shared_device=True,reporting=True,
                    deferred=True,root_snapshot=root,external_sources=True,reporting_order=args.reporting_order)
                try:
                    restore_memory(bad,dict(record,bindings=record['bindings'][1:]))
                except Exception as error:
                    rejected = str(error)
                else:
                    raise AssertionError('restore accepted a missing immutable binding')
                bad.close()
                log = bad.vm.log.read_text()
                assert 'idax/native' in log and ('Invalid argument' in log or '-22' in log),log
                shutil.copyfile(bad.vm.log,output/f'{label}-rejected-binding.log')
            finally:
                if bad:
                    bad.close()
                bad_backend.close()
        result = dict(system=system, pair=pair, checkpoint=cp, memory=record, restores=restores,
            file_workflow_ns=file_workflow_ns,disk_prepare_ns=disk_prepare_ns,
            root_publish_ns=root_publish_ns,restore_setup_ns=restore_setup_ns,restored_access_ns=restored_access_ns,
            pfns=pfns['source_offset_comparison'], writes=writes,
            rejected_missing_binding=rejected,
            stopped=[s.stop() for s in sessions], kernel_diagnostics=[])
        save(output/f'{label}.json', result)
    finally:
        close_runtime(work,output,label,[s.guest for s in sessions if s.guest],
            [s.backend for s in sessions if s.backend])


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--native-only',action='store_true')
    p.add_argument('--profile',default='basic')
    p.add_argument('--rounds',type=int,choices=[1,3,5],default=1)
    p.add_argument('--negative',action='store_true')
    p.add_argument('--reporting-order',type=int,choices=[0,9],default=9)
    p.add_argument('--baseline',type=Path,default=ROOT/'build/native-p34-baseline-target/release/uvm-ublk-daemon')
    args = p.parse_args()
    args.stage = 'vm'
    args.output = args.output.resolve()
    args.output.mkdir(parents=True,exist_ok=False)
    work = Path(tempfile.mkdtemp(prefix='nv-',dir=ROOT/'runtime'))
    ksm = Path('/sys/kernel/mm/ksm/run').read_text()
    save(args.output/'config.json',dict(rounds=args.rounds,vcpus=4,ram_mib=3072,working_set_mib=256,modified_mib=4,
        consumers=2,free_page_reporting=True,free_page_hint=True,layer_digest=False,
        reporting_order=args.reporting_order,memory_settle_seconds=3,host_cache='fixture evicted before each sample',
        vcpu_host=[2,4,6,8],backend_host=[10,12],emulator_host=[14,16],buffer_mib=4,queue=1,
        kernel=Path(ROOT/f'build/kernel-{args.profile}/release.txt').read_text().strip(),
        governor=Path('/sys/devices/system/cpu/cpu2/cpufreq/scaling_governor').read_text().strip(),
        content_check='byte and source-offset PFN comparisons outside timing',
        completion='frozen disk plus QEMU RAM/device migration; external sources bound before RAM load'))
    try:
        run('sudo','-n','tee','/sys/kernel/mm/ksm/run',input='0\n',text=True,stdout=subprocess.DEVNULL)
        raw,packed = prepare(work)
        for pair in range(1,args.rounds+1):
            for system in (['native'] if args.native_only else
                    ['native','overlaybd'] if pair%2 else ['overlaybd','native']):
                save(args.output/f'vm-{pair}-{system}-cache.json',cold_fixture(packed))
                sample(work/f'{pair}-{system}',args.output,raw,packed,system,pair,args)
    except BaseException as error:
        save(args.output/'error.json',dict(type=type(error).__name__,error=str(error)))
        raise
    finally:
        run('sudo','-n','rm','-rf','--',work)
        run('sudo','-n','tee','/sys/kernel/mm/ksm/run',input=ksm,text=True,stdout=subprocess.DEVNULL)
        save(args.output/'cleanup.json',dict(runtime_removed=not work.exists(),ksm_restored=ksm.strip()))


if __name__=='__main__':
    main()
