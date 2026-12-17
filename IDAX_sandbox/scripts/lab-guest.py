#!/usr/bin/env python3
"""Run Firecracker acceptance on an owned host with KVM_IDAX_SOURCE."""
from pathlib import Path
import json
import os
import secrets
import socket
import socketserver
import select
import shutil
import subprocess
import sys
import threading
import time
import urllib.request

ROOT = Path('/mnt/IDAX_sandbox')


class RegistryProxy(socketserver.BaseRequestHandler):
    def handle(self):
        with socket.create_connection(('10.0.2.2',15000)) as remote:
            endpoints=[self.request,remote]
            while True:
                ready,_,_=select.select(endpoints,[],[],60)
                if not ready:return
                for source in ready:
                    data=source.recv(262144)
                    if not data:return
                    (remote if source is self.request else self.request).sendall(data)


def setup_service(mode='idax',launch=True):
    package=Path('/host/build/lab-package')
    # The packaged C++ converter validates its default before parsing the
    # explicit --service_config_path. Only this owned laboratory host is changed.
    Path('/etc/overlaybd').mkdir(exist_ok=True)
    Path('/etc/overlaybd/overlaybd.json').write_text('{}\n')
    shutil.copytree(package/'lib',ROOT/'build/lib')
    shutil.copytree(package/'xtables',ROOT/'build/xtables')
    shutil.copy2(package/'bin/xtables-legacy-multi','/usr/local/bin/xtables-legacy-multi')
    for name in ('curl','jq','sudo','umoci','zstd'):
        shutil.copy2(package/'bin'/name,Path('/usr/local/bin')/name)
    for name in ('iptables','iptables-restore','iptables-save'):
        Path('/usr/local/bin',name).symlink_to('xtables-legacy-multi')
    os.environ.update(LD_LIBRARY_PATH=str(ROOT/'build/lib'),XTABLES_LIBDIR=str(ROOT/'build/xtables'),
        PATH='/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',XDG_CONFIG_HOME=str(ROOT/'runtime/cli'),
        REGCTL_CONFIG=str(ROOT/'runtime/regctl.json'),API_ADDR='127.0.0.1:18080',AENV_API_KEY=secrets.token_urlsafe(32))
    # Use the matching loader as well as libc for host-built ELF binaries.
    for name in ('server','aenv','uvm-ublk-daemon','idax-native'):
        path=ROOT/'build/integrated/cargo/release'/name;path.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(Path('/host/build/integrated/cargo/release')/name,path)
    shutil.copytree('/host/config',ROOT/'config')
    build = ROOT / 'build/integrated'
    source = Path('/host/build/integrated')
    (build / 'assets').mkdir(exist_ok=True)
    for name in ('regctl', 'overlaybd'):
        run('cp', '-r', '--sparse=always', source / 'assets' / name, build / 'assets')
    # The host already verified the source build. Copying into the lab changes
    # local filesystem identities, while the portable build ID stays unchanged.
    runner = ROOT.parent / 'evaluation/workloads/runner'
    runner.mkdir(parents=True)
    shutil.copy2(package / 'backends.py', runner / 'backends.py')
    sys.path.insert(0, str(ROOT.parent))
    from IDAX_sandbox.scripts.build_manifest import artifacts, build_identity
    manifest = json.loads((source / 'build-manifest.json').read_text())
    manifest['artifacts'] = artifacts(build, 'integrated')
    if build_identity(manifest) != manifest['build_id']:
        raise RuntimeError('Copied lab artifacts differ from host build')
    (build / 'build-manifest.json').write_text(json.dumps(manifest))
    (ROOT/'runtime/aenv').mkdir(parents=True)
    run('cp','-r','--sparse=always',str(package/'image-cache'),str(ROOT/'runtime/aenv'))
    for path in (ROOT/'runtime/aenv/image-cache').rglob('*.json'):
        path.write_text(path.read_text().replace('/tmp/idax-m1-shao',str(ROOT)).replace('/home/shao/IncrementalDAX/IDAX_sandbox',str(ROOT)))
    (ROOT/'runtime/regctl.json').write_text(json.dumps({'hosts':{'localhost:15000':{'tls':'disabled'}}}))
    creds=ROOT/'runtime/cli/aenv/credentials';creds.parent.mkdir(parents=True)
    creds.write_text('url = "http://127.0.0.1:18080"\napi_key = '+json.dumps(os.environ['AENV_API_KEY'])+'\n');creds.chmod(0o600)
    run(sys.executable,str(ROOT/'scripts/configure.py'),'--mode',mode)
    proxy=socketserver.ThreadingTCPServer(('127.0.0.1',15000),RegistryProxy)
    threading.Thread(target=proxy.serve_forever,daemon=True).start()
    if not launch:return None,proxy,None
    log=open(ROOT/'results/server.log','wb')
    server=subprocess.Popen([str(ROOT/'build/integrated/cargo/release/server'),'--config',str(ROOT/f'runtime/{mode}.toml')],stdout=log,stderr=subprocess.STDOUT)
    deadline=time.monotonic()+30
    while True:
        if server.poll() is not None:raise RuntimeError('AgentENV exited; see server.log')
        try:
            with urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:18080/sandboxes',headers={'X-API-Key':os.environ['AENV_API_KEY']}),timeout=1):break
        except OSError:
            if time.monotonic()>deadline:raise
            time.sleep(.1)
    return server,proxy,log


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def main():
    phase=sys.argv[1] if len(sys.argv)>1 else 'p1'
    ROOT.mkdir(parents=True)
    for name in ('scripts', 'tests'):
        shutil.copytree(Path('/host') / name, ROOT / name)
    for name in ('build/integrated/kernel/vmlinux', 'build/integrated/tools.ext4', 'build/integrated/smoke-root.ext4',
                 'build/integrated/firecracker-target/x86_64-unknown-linux-musl/release/firecracker'):
        target = ROOT / name
        target.parent.mkdir(parents=True, exist_ok=True)
        run('cp', '--sparse=always', str(Path('/host') / name), str(target))
    (ROOT / 'results').mkdir()
    service=None
    try:
        if phase!='p1':service=setup_service(mode='overlaybd' if phase=='p0' else 'idax',launch=phase!='p4')
        if phase=='p4':
            shutil.copytree('/host/build/workload',ROOT/'build/workload')
            shutil.copytree('/host/src/measure',ROOT/'src/measure')
        test_script=sys.argv[2] if len(sys.argv)>2 and sys.argv[2] else None
        run(sys.executable, str(Path('/host')/test_script if test_script else ROOT/f'tests/{phase}.py'))
        report = json.loads((ROOT / f'results/{phase}.json').read_text())
        assert report['passed'], report
        print('IDAX_LAB_PASS', flush=True)
    finally:
        if service:
            server,proxy,log=service
            if server:server.terminate();server.wait(timeout=15)
            proxy.shutdown()
            if log:log.close()
        for source in (ROOT / 'results').rglob('*'):
            if source.is_file() and source.suffix in ('.json','.jsonl','.log','.diff','.tar','.csv','.tsv'):
                target=Path('/out')/source.relative_to(ROOT)
                target.parent.mkdir(parents=True,exist_ok=True)
                shutil.copyfile(source,target)


if __name__ == '__main__':
    main()
