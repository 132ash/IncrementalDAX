#!/usr/bin/env python3
"""Five focused lifecycle/capture checks, with direct mmap/PFN/byte evidence."""
import argparse
import json
import os
from pathlib import Path
import shutil
import time

from lifecycle import ROOT, WORK, CONFIG, cli, http, start, probe, complete_chain, command, processes, cleanup_wait, native_server_fds


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--smoke',action='store_true');args=parser.parse_args()
    assert os.geteuid()==0
    output=ROOT/'results/runs'/('snapshot_isolation-'+time.strftime('%Y%m%d-%H%M%S',time.gmtime()));output.mkdir(parents=True)
    report=dict(phase='snapshot_isolation',passed=False,run=str(output.relative_to(ROOT)),steps=[])
    owned=[];before=processes();devices=set(Path('/dev').glob('ublkb*'))
    before_fds=native_server_fds()
    try:
        parent,runtime=start();owned.append(parent)
        base=command(runtime/'idax.sock',dict(op='query'))
        base_inodes={(b['device'],b['inode']) for b in base['state']['bindings'] if b}
        size=(1 if args.smoke else 32)<<20
        payload=b''.join(bytes([1+n%251])*4096 for n in range(size//4096))
        source=output/'payload.bin';source.write_bytes(payload)
        cli('upload',parent,str(source),'/root/branch.bin')
        probe(runtime,'/root/branch.bin') # resident new pages must be handed off
        (runtime/'idax-capture-probe').write_text(json.dumps({'bytes':32<<20}))
        old=set(WORK.glob('agentenv-fc-*'));t=time.monotonic_ns()
        response=http('/sandboxes/'+parent+'/fork',{'count':1 if args.smoke else 4})
        report['fork_ns']=time.monotonic_ns()-t
        children=[r['sandbox']['sandboxID'] for r in response if r.get('sandbox')]
        owned.extend(children)
        assert len(children)==(1 if args.smoke else 4),response
        runtimes=sorted(set(WORK.glob('agentenv-fc-*'))-old)
        assert len(runtimes)==len(children)
        mappings=[]
        for n,directory in enumerate(runtimes):
            view=complete_chain(directory,'/root/branch.bin',payload,base_inodes)
            (output/f'fork-chain-{n}.json').write_text(json.dumps(view)+'\n')
            mappings.append([p['host_pfn'] for p in view['pages']])
        assert all(m==mappings[0] for m in mappings)
        capture=json.loads((runtimes[0]/'idax-config.json').read_text())['restore']
        metadata=json.loads(Path(capture).read_text())
        ram=json.loads((Path(capture).parent.parent/'mem_overlaybd/ram-export.json').read_text())
        # These <=512 MiB x86 guests have one low DRAM region; image offset ==
        # GPA. General export code accumulates slots, including the 4 GiB gap.
        assert ram['memory_size']<=512<<20
        saved_ranges=[r for r in ram['ranges'] if r['discarded'] and not r['zeroed']]
        reused=[p for p in metadata['reuse_probe']['pages'] if any(r['image_offset']<=p['gpa']<r['image_offset']+r['length'] for r in saved_ranges)]
        # Keep the complete evidence even when the allocator did not exercise
        # reuse; an unexercised race is a failed gate, never a safety pass.
        (output/'reuse-diagnostic.json').write_text(json.dumps({'probe':metadata['reuse_probe'],'ram':ram,'reused_pages':len(reused)})+'\n')
        assert reused,'test did not actually reuse any reported/discarded PFN'
        for directory in runtimes:
            checked=command(directory/'idax-broker.sock',{'op':'verify-reuse'})
            assert checked['byte_compare'] and checked['bytes']==32<<20
        report['steps'].append(dict(report_then_reuse=True,bytes=32<<20,proven_reused_pages=len(reused),
            zero_pages=ram['zero_pages'],skipped_zero_pages=ram['skipped_zero_pages']))
        (output/'reuse-proof.json').write_text(json.dumps({'reused':reused,'ram':ram})+'\n')
        for n,sid in enumerate(children):
            text='branch-'+str(n)
            cli('exec',sid,'--','sh','-c',f"printf '{text}' | dd of=/root/branch.bin bs=1 conv=notrunc 2>/dev/null")
            dest=output/f'child-{n}.bin';cli('download',sid,'/root/branch.bin',str(dest))
            assert dest.read_bytes()==text.encode()+payload[len(text):]
        dest=output/'parent.bin';cli('download',parent,'/root/branch.bin',str(dest));assert dest.read_bytes()==payload
        (output/'parent-after-download.json').write_text(json.dumps(probe(runtime,'/root/branch.bin'))+'\n')
        report['steps'].append(dict(direct_fork=True,children=len(children),new_source_shared_pages=len(mappings[0]),write_isolation=True))
        cli('delete',parent);owned.remove(parent)
        for directory in runtimes:
            bundle=json.loads((directory/'idax-restored/idax.json').read_text())
            assert all(Path(b['path']).is_file() for b in bundle['bindings'])
        for child in children:assert cli('exec',child,'--','stat','-c','%s','/root/branch.bin')==str(size)
        for child in children:cli('delete',child);owned.remove(child)
        # Independent scenario: aenv download uses sendfile and can retain TCP
        # page pins, which handoff correctly excludes. This parent has never
        # been forked or downloaded; capture is not an incidental second fork.
        parent,runtime=start();owned.append(parent)
        cli('upload',parent,str(source),'/root/branch.bin')
        probe(runtime,'/root/branch.bin')
        snapshot=cli('snapshot','create',parent).splitlines()[0].split()[-1]
        (output/'parent-after-snapshot.json').write_text(json.dumps(probe(runtime,'/root/branch.bin'))+'\n')
        cli('delete',parent);owned.remove(parent)
        restored,restored_runtime=start(snapshot);owned.append(restored)
        (output/'repository-before-check.json').write_text(json.dumps(probe(restored_runtime,'/root/branch.bin'))+'\n')
        restored_view=complete_chain(restored_runtime,'/root/branch.bin',payload,base_inodes)
        (output/'repository-chain.json').write_text(json.dumps(restored_view)+'\n')
        cli('exec',restored,'--','sh','-c','echo second-generation > /root/second.txt')
        second=cli('snapshot','create',restored).splitlines()[0].split()[-1]
        report['steps'].append(dict(repository_snapshot=snapshot,parent_deleted=True,restored=restored,second_snapshot=second))
        old_pid=__import__('lifecycle').runtime_process(restored_runtime)
        cli('pause',restored)
        assert not Path(f'/proc/{old_pid}').exists(),'pause did not stop original VM'
        cli('resume',restored)
        assert cli('exec',restored,'--','cat','/root/second.txt')=='second-generation'
        report['steps'].append(dict(pause_stop_build_from_paused_state=True,old_pid_gone=True))
        cli('delete',restored);owned.remove(restored)
        # Faults are internal local markers; the public interface is unchanged.
        for point in ('seal','root','ram'):
            sid,directory=start();owned.append(sid)
            existing=cli('snapshot','list','--sandbox-id',sid,'--output','json')
            (directory/'idax-fault').write_text(point)
            try:cli('snapshot','create',sid)
            except RuntimeError as error:
                assert 'invalidated' in str(error),str(error)
            else:raise AssertionError('injected capture unexpectedly published')
            assert cli('snapshot','list','--sandbox-id',sid,'--output','json')==existing
            report['steps'].append(dict(fault=point,terminal=True,no_snapshot_published=True))
        report['lifecycle_passed']=True
        report['passed']=not args.smoke and CONFIG['firecracker']['idax_require_kvm_source']
    except Exception as error:
        report['error']=str(error)
        debug=output/'failure-debug';debug.mkdir(exist_ok=True)
        for path in WORK.rglob('*'):
            if path.is_file() and path.name in ('idax-broker.log','native.log','idax.json','capture-timing.json'):
                target=debug/path.relative_to(WORK);target.parent.mkdir(parents=True,exist_ok=True)
                try:shutil.copyfile(path,target)
                except OSError:pass
        for path in (ROOT/'runtime/aenv').rglob('*.log'):
            if path.is_file():
                target=debug/path.relative_to(ROOT/'runtime/aenv');target.parent.mkdir(parents=True,exist_ok=True)
                try:shutil.copyfile(path,target)
                except OSError:pass
        raise
    finally:
        for sid in owned:
            try:cli('delete',sid)
            except Exception as error:
                if '404' not in str(error):report.setdefault('cleanup_errors',[]).append(str(error))
        report['cleanup']=cleanup_wait(before,devices)
        report['cleanup']['new_native_server_fds']=[row for row in native_server_fds() if row not in before_fds]
        if any(report['cleanup'].values()) or report.get('cleanup_errors'):report['passed']=False
        (output/'result.json').write_text(json.dumps(report,indent=2)+'\n')
        (ROOT/'results'/('snapshot_isolation-smoke.json' if args.smoke else 'snapshot_isolation.json')).write_text(json.dumps(report,indent=2)+'\n')
        print(json.dumps(report,indent=2))


if __name__=='__main__':main()
