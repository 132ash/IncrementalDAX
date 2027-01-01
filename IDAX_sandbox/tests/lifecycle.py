"""Use the existing CLI/HTTP surface; diagnostics use internal local sockets."""
import json
import os
from pathlib import Path
import time
import tomllib
import urllib.request

from overlay_lifecycle import ROOT, CREDS, cli
from shared_mapping import host_pfn
from idax_lifecycle import command, processes

CONFIG=tomllib.loads((ROOT/'runtime/idax.toml').read_text())
WORK=Path(CONFIG['home_path'])/'firecracker-work'


def http(path,body=None,method=None):
    request=urllib.request.Request(CREDS['url']+path,data=None if body is None else json.dumps(body).encode(),
        headers={'X-API-Key':CREDS['api_key'],'Content-Type':'application/json'},method=method)
    try:
        with urllib.request.urlopen(request,timeout=180) as response:
            data=response.read()
            return json.loads(data) if data else None
    except urllib.error.HTTPError as error:
        raise RuntimeError(f'HTTP {error.code}: '+error.read().decode()) from None


def runtime_process(directory):
    for pid in processes():
        try:
            if Path(f'/proc/{pid}/cwd').resolve()==directory.resolve():return pid
        except OSError:pass
    raise AssertionError('no live FC in '+str(directory))


def start(image='localhost:15000/idax/alpine:local'):
    before=set(WORK.glob('agentenv-fc-*'))
    options=['--cold','--cpu','2','--memory','512'] if '/' in image else []
    sid=cli('start',*options,'-d','--timeout','1200',image)
    fresh=set(WORK.glob('agentenv-fc-*'))-before
    assert len(fresh)==1,fresh
    return sid,fresh.pop()


def probe(directory,path):
    return command(directory/'idax-broker.sock',dict(op='probe-mmap',path=path))


def complete_chain(directory,path,expected,excluded_inodes=()):
    view=probe(directory,path)
    state=command(directory/'idax.sock',dict(op='query'))
    pid=runtime_process(directory)
    assert state['source_hints'] or not CONFIG['firecracker']['idax_require_kvm_source']
    assert len(view['pages'])*4096==len(expected)
    assert view['sum']==sum(expected)
    bindings=state['state']['bindings'];windows=list(state['state']['windows'].values())
    sources={};fds={}
    try:
        metadata=json.loads((directory/'idax-restored/idax.json').read_text()) if (directory/'idax-restored/idax.json').is_file() else None
        if metadata:sources={b['index']:b['path'] for b in metadata['bindings']}
        for page in view['pages']:
            offset=page['gpa']-state['state']['aperture']
            assert 0<=offset<state['state']['capacity'],'file page lies in ordinary guest RAM'
            if offset>=state['state']['capacity']-(1<<30):
                match=[w for w in windows if w['offset']<=offset<w['offset']+w['length']]
                assert len(match)==1
                window=match[0];binding=bindings[window['index']]
                source=window['source']+offset-window['offset']
            else:
                match=[b for b in bindings if b and b['offset']<=offset<b['offset']+b['length']]
                assert len(match)==1
                binding=match[0];source=offset
            key=(binding['device'],binding['inode'])
            assert key not in excluded_inodes,'new file reused a base-image source'
            file_offset=binding['file_offset']+source-binding['offset']
            expected_page=expected[page['offset']:page['offset']+4096]
            assert page['head']==list(expected_page[:16])
            if sources:
                if binding['index'] not in fds:fds[binding['index']]=os.open(sources[binding['index']],os.O_RDONLY)
                assert os.pread(fds[binding['index']],4096,file_offset)==expected_page,'source body byte mismatch'
            hva=state['hva']+offset
            page.update(hva=hva,host_pfn=host_pfn(pid,hva),source_device=key[0],source_inode=key[1],source_offset=file_offset)
        return view
    finally:
        for fd in fds.values():os.close(fd)


def cleanup_wait(before,devices):
    deadline=time.monotonic()+10
    while processes()-before and time.monotonic()<deadline:time.sleep(.1)
    return dict(new_processes=sorted(processes()-before),new_devices=sorted(str(p) for p in set(Path('/dev').glob('ublkb*'))-devices))


def native_server_fds():
    result=[]
    for proc in Path('/proc').iterdir():
        if not proc.name.isdigit():continue
        try:
            if b'/build/integrated/cargo/release/server\x00' not in (proc/'cmdline').read_bytes():continue
            for fd in (proc/'fd').iterdir():
                try:
                    target=os.readlink(fd)
                    if any(part in target for part in ('/native-cache/','/idax/','/idax-restored/','/native/')):
                        result.append((int(proc.name),fd.name,target))
                except OSError:pass
        except OSError:pass
    return sorted(result)
