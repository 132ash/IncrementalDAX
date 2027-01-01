#!/usr/bin/env python3
"""CLI lifecycle, actual base-file mmap PFNs, and owned-resource cleanup."""
import json
import os
from pathlib import Path
import sys
import time
import tomllib

from overlay_lifecycle import ROOT, cli
from shared_mapping import host_pfn
sys.path.insert(0,str(ROOT/'scripts'))
from control import command


def processes():
    result=set()
    for entry in Path('/proc').iterdir():
        if not entry.name.isdigit():continue
        try:
            cmd=(entry/'cmdline').read_bytes()
            if b'/idax-native\x00' in cmd or b'/broker.py\x00' in cmd or b'/firecracker\x00' in cmd:
                result.add(int(entry.name))
        except OSError:pass
    return result


def main():
    assert os.geteuid()==0,'run with sudo'
    config=tomllib.loads((ROOT/'runtime/idax.toml').read_text())
    work=Path(config['home_path'])/'firecracker-work'
    before=processes();devices=set(Path('/dev').glob('ublkb*'))
    report=dict(phase='idax_lifecycle',passed=False,steps=[]);sandboxes=[]
    directory=ROOT/'results/runs'/('idax_lifecycle-'+time.strftime('%Y%m%d-%H%M%S',time.gmtime()))
    directory.mkdir(parents=True)
    try:
        mappings=[]
        for n in range(2):
            old=set(work.glob('agentenv-fc-*'))
            sid=cli('start','--cold','-d','--timeout','600','--cpu','2','--memory','512','localhost:15000/idax/alpine:local')
            sandboxes.append(sid)
            fresh=set(work.glob('agentenv-fc-*'))-old
            assert len(fresh)==1,fresh
            runtime=fresh.pop()
            pids=[]
            for pid in processes()-before:
                try:
                    if (Path('/proc')/str(pid)/'cwd').resolve()==runtime.resolve():pids.append(pid)
                except OSError:pass
            assert len(pids)==1,pids
            state=command(runtime/'idax.sock',dict(op='query'))
            view=command(runtime/'idax-broker.sock',dict(op='probe-mmap',path='/usr/lib/libcrypto.so.3'))
            pfns=[]
            for page in view['pages']:
                offset=page['gpa']-state['state']['aperture']
                assert 0<=offset<state['state']['capacity'],'base file page is ordinary private guest RAM'
                hva=state['hva']+offset
                page.update(hva=hva,host_pfn=host_pfn(pids[0],hva))
                pfns.append(page['host_pfn'])
            mappings.append(pfns)
            (directory/f'mapping-{n}.json').write_text(json.dumps(view,indent=2)+'\n')
            report['steps'].append(dict(start=sid,base_shared_pages=len(pfns),source_hints=state['source_hints']))
        assert mappings[0]==mappings[1] and len(mappings[0])>100
        payload=bytes(range(256))*4096
        upload=directory/'upload.bin';download=directory/'download.bin';upload.write_bytes(payload)
        cli('upload',sandboxes[0],str(upload),'/root/upload.bin')
        output=cli('exec',sandboxes[0],'--','sh','-c','cp /root/upload.bin /root/result.bin; printf cli-native-ok')
        assert output=='cli-native-ok',output
        cli('download',sandboxes[0],'/root/result.bin',str(download))
        assert download.read_bytes()==payload
        report['steps'].append(dict(upload_exec_download_bytes=len(payload),direct_byte_compare=True))
        report['core_lifecycle_passed']=True
        report['passed']=all(step.get('source_hints',True) for step in report['steps'])
    except Exception as error:
        report['error']=str(error);raise
    finally:
        for sid in sandboxes:
            try:cli('delete',sid)
            except Exception as error:report.setdefault('cleanup_errors',[]).append(str(error))
        deadline=time.monotonic()+10
        while processes()-before and time.monotonic()<deadline:time.sleep(.1)
        report['cleanup']=dict(new_processes=sorted(processes()-before),new_devices=[str(p) for p in set(Path('/dev').glob('ublkb*'))-devices])
        if any(report['cleanup'].values()) or report.get('cleanup_errors'):report['passed']=False
        if not config['firecracker']['idax_require_kvm_source']:report['host_mode']='unpatched development host; repeat on patched host'
        (directory/'result.json').write_text(json.dumps(report,indent=2)+'\n')
        (ROOT/'results/idax_lifecycle.json').write_text(json.dumps(report,indent=2)+'\n')
        print(json.dumps(report,indent=2))


if __name__=='__main__':main()
