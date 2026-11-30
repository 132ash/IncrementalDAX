"""32 overwrite/checkpoint generations with four complete fanout cutpoints."""
import gc
import json
import os
from pathlib import Path
import time
from demand_branch import branch
from native_e1 import run,save


def source_fds(pid):
    count=0
    for path in Path(f'/proc/{pid}/fd').iterdir():
        try:count+=os.readlink(path).endswith('.data')
        except FileNotFoundError:pass
    return count


def rollout(parent,sessions,work,output,raw,packed,system,args):
    rows=[];cuts=[]
    for generation in range(1,33):
        changed=parent.call('trajectory-lifecycle',bench='lifecycle',generation=generation,write=True)
        parent.call('write',file='chain',bytes=4<<20,byte=81+generation)
        fanout=None
        if generation%8==0:
            cut=work/f'cut-{generation}';cut.mkdir();cuts.append(cut)
            args.generation=2*generation
            fanout=branch(parent,sessions,cut,output,raw,packed,system,args)
            checkpoint=fanout['checkpoint']
            fanout['chain_verification']=[child.call('verify',file='chain',changed=4<<20,byte=81+generation) for child in sessions[1:]]
            fanout['lifecycle_verification']=[child.call('trajectory-lifecycle',bench='lifecycle',generation=generation) for child in sessions[1:]]
            for child in sessions[1:]:
                child.stop();child.close()
                if child.catalog:child.catalog.records.close()
            del sessions[1:]
            gc.collect()
            if len(cuts)>2:run('sudo','-n','rm','-rf','--',cuts.pop(0))
        else:checkpoint=parent.checkpoint([],2*generation)
        parent.call('verify',file='chain',changed=4<<20,byte=81+generation)
        verified=parent.call('trajectory-lifecycle',bench='lifecycle',generation=generation)
        if parent.catalog:
            for file in changed['files']:
                record=parent.catalog.records[file['ino']]
                assert bool(record['extents'])==(file['size']>=parent.catalog.min_native_bytes or file['file']=='trained-small'),record
        retired=[]
        if parent.bindings:
            # Retirement is asynchronous; this bounded inference interval is
            # reported separately, before measuring zero-reference bindings.
            start=time.perf_counter_ns()
            while time.perf_counter_ns()-start<200_000_000:
                retired.extend(parent.bindings.reclaim());time.sleep(.02)
            bindings=parent.bindings.manager.bindings
            state=parent.call('observe',file='chain')
            stats=dict(binding_count=len(bindings),aperture_bytes=sum(b['length'] for b in bindings),
                zero_reference_bindings=sum(b['refs']==0 for b in bindings),retired=retired,
                retire_ns=time.perf_counter_ns()-start,device=state['memmap'],
                backend_fds=len(list(Path(f'/proc/{parent.backend.pid}/fd').iterdir())),
                qemu_source_fds=source_fds(parent.guest.vm.process.pid))
            assert stats['zero_reference_bindings']==0,stats
            stats['catalog']=parent.catalog.records.metrics()
            stats['sealed_layers']=len(json.loads((parent.backend.directory/'image.json').read_text())['lowers'])
            preparation=getattr(parent.catalog,'preparation',None)
            stats['preparation']=preparation.report() if preparation else None
        else:stats={}
        row=dict(generation=generation,checkpoint=checkpoint,resources=stats,lifecycle_changed=changed,lifecycle_verified=verified,
            retained_cutpoints=len(cuts),retained_snapshot_bytes=sum(p.stat().st_size for cut in cuts for p in cut.rglob('ram.state')),fanout=fanout)
        rows.append(row);save(output/f'rollout-{args.variant}-progress.json',rows)
    retained=[]
    if system=='native':
        from native_e1 import Native,Guest
        from native_memory import restore_memory
        for cut in cuts:
            generation=int(cut.name.split('-')[-1])
            replay=type(parent).__new__(type(parent));replay.work=work/f'replay-{generation}';replay.work.mkdir()
            replay.system=system;replay.packed=packed;replay.backend=replay.guest=replay.bindings=replay.catalog=None
            replay.snapshots=[];sessions.append(replay)
            replay.backend=Native(replay.work/'active',packed,snapshot=cut/'disk.json',image_bytes=raw.stat().st_size,
                binary=getattr(args,'native_binary',None),direct_io=True,cpu_affinity=list(range(16,24)))
            replay.guest=Guest(replay.work/'vm',replay.backend.device,profile=args.profile,
                script='native_checkpoint_guest.py',shared_device=True,reporting=True,deferred=True,
                root_snapshot=cut/'root.qcow2',external_sources=True,reporting_order=args.reporting_order,
                file_thp=args.file_thp,aperture_bytes=args.aperture_bytes,expedited_rcu=True,
                vcpu_cpus=[1,3,5,7],control_cpus=list(range(16,24)))
            record=json.loads((cut/'memory/memory.json').read_text())
            restored=restore_memory(replay.guest,record);replay.call('thaw')
            verified=replay.call('verify',file='chain',changed=4<<20,byte=81+generation)
            shared=replay.call('mapping-verify',file='shared')
            lifecycle=replay.call('trajectory-lifecycle',bench='lifecycle',generation=generation)
            stopped=replay.stop();replay.close();sessions.remove(replay)
            retained.append(dict(generation=generation,restored=restored,chain=verified,shared=shared,lifecycle=lifecycle,stopped=stopped))
    save(output/f'rollout-{args.variant}-retained.json',retained)
    return rows
