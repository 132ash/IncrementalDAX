"""Local unprivileged Firecracker controls, shared by storage smoke tests and workload replay."""
from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import time

from evaluation.shale.src.build import BUILD

FIRECRACKER = BUILD / 'firecracker'


def connect(sock, folder, name):
    # AF_UNIX limits sun_path to 108 bytes. A path relative to an open
    # directory works for deep batch hierarchies, without changing cwd.
    fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY)
    try:
        sock.connect(f'/proc/self/fd/{fd}/{name}')
    finally:
        os.close(fd)


def wait_for(proc, folder, marker=None):
    end = time.monotonic() + 60
    while time.monotonic() < end and proc.poll() is None:
        if marker is None:
            if (folder / 'fc.sock').exists():
                return
        else:
            data = (folder / 'console.log').read_text(errors='replace')
            if 'SMOKE_FAIL' in data:
                break
            if marker in data:
                return
        time.sleep(.01)
    raise RuntimeError(f'{folder}: missing {marker}, VMM status {proc.poll()}')


def request(folder, path, **body):
    conn = http.client.HTTPConnection('localhost', timeout=45)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(45)
        connect(sock, folder, 'fc.sock')
        conn.sock = sock
        conn.request('PATCH' if path == '/vm' else 'PUT', path, json.dumps(body),
                     {'Content-Type': 'application/json'})
        answer = conn.getresponse()
        if answer.status != 204:
            raise RuntimeError((answer.status, answer.read()))


def snapshot(folder, parent):
    if parent:
        subprocess.run(['cp', '--sparse=always', parent / 'memory', folder / 'memory'], check=True)
    started = time.monotonic_ns()
    request(folder, '/vm', state='Paused')
    request(folder, '/snapshot/create', snapshot_type='Diff',
            snapshot_path='state', mem_file_path='memory')
    for name in ('memory', 'state', 'upper.raw'):
        with (folder / name).open('rb') as f:
            os.fsync(f.fileno())
    elapsed_ms = (time.monotonic_ns() - started) / 1e6
    log = (folder / 'console.log').read_text(errors='replace')
    precopy_ms = int(re.search(r'shale: precopy_us (\d+)', log)[1]) / 1000
    return dict(precopy_ms=precopy_ms, capture_ms=elapsed_ms, remaining_ms=elapsed_ms - precopy_ms)


def evidence(pid, folder, index, parent, dax):
    paths = [Path(p) for p in json.loads((index / 'layers.json').read_text())]
    paths.append(folder / 'upper.raw')
    proc = Path('/proc') / str(pid)
    mappings = (proc / 'maps').read_text()
    if parent and not any(line.split()[1] == 'rw-p' and line.endswith(str(parent / 'memory'))
                          for line in mappings.splitlines()):
        raise RuntimeError('RAM was not restored from a private parent mapping')
    facts = {}
    for target in paths:
        matches = [p for p in (proc / 'fd').iterdir() if os.readlink(p) == str(target)]
        if dax:
            perms = 'rw-s' if target == paths[-1] else 'r--s'
            if not any(line.split()[1] == perms and line.endswith(str(target))
                       for line in mappings.splitlines()):
                raise RuntimeError(f'missing shared map for {target}')
            facts[target.name + '-' + str(target.stat().st_ino)] = perms
        else:
            flags = [int(next(s for s in (proc / 'fdinfo' / p.name).read_text().splitlines()
                              if s.startswith('flags:')).split()[1], 8) for p in matches]
            if not flags or not all(v & os.O_DIRECT for v in flags):
                raise RuntimeError(f'missing O_DIRECT on {target}')
            facts[target.name + '-' + str(target.stat().st_ino)] = 'O_DIRECT'
    (folder / 'maps.txt').write_text(mappings)
    return facts


@contextmanager
def start(folder, index, config_data, parent, capacity):
    folder.mkdir()
    with (folder / 'upper.raw').open('xb') as f:
        f.truncate(capacity)
    command = [FIRECRACKER, '--api-sock', 'fc.sock']
    if not parent:
        (folder / 'config.json').write_text(json.dumps(config_data, indent=2))
        command += ['--config-file', 'config.json']
    with (folder / 'console.log').open('xb') as log:
        proc = subprocess.Popen(command, cwd=folder, stdin=subprocess.PIPE, stdout=log,
                                stderr=subprocess.STDOUT, env=dict(os.environ, SHARE_INDEX=str(index)))
        try:
            if parent:
                wait_for(proc, folder)
                request(folder, '/snapshot/load', snapshot_path=str(parent / 'state'),
                        mem_backend=dict(backend_type='File', backend_path=str(parent / 'memory')),
                        resume_vm=True, track_dirty_pages=True)
            else:
                wait_for(proc, folder, 'SMOKE_READY')
            yield proc
        finally:
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            proc.stdin.close()
