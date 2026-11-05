#!/usr/bin/env python3
"""Check failed DAX activation and retry against a paused QEMU device."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'linux/qemu'))
from qmp import QMP, QMPError


def mapped_at(pid, address, length):
    text = Path(f'/proc/{pid}/maps').read_text()
    for line in text.splitlines():
        fields = line.split(maxsplit=5)
        first, last = (int(value, 16) for value in fields[0].split('-'))
        if first <= address and address + length <= last:
            return dict(first=first, last=last, permissions=fields[1],
                        inode=int(fields[4]), path=fields[5] if len(fields) == 6 else '')
    raise AssertionError('activation left a hole in the DAX aperture')


def read_memory(pid, address, length):
    with open(f'/proc/{pid}/mem', 'rb', buffering=0) as memory:
        return os.pread(memory.fileno(), length, address)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--qemu', type=Path, default=ROOT / 'build/qemu/qemu-system-x86_64')
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    qemu = args.qemu.resolve()
    helper = output / 'activation-fault.so'
    subprocess.run(['cc', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror', '-shared', '-fPIC',
        str(Path(__file__).with_name('qemu_activation_fault.c')), '-ldl', '-o', str(helper)], check=True)
    result = dict(qemu=str(qemu), qemu_sha256=hashlib.sha256(qemu.read_bytes()).hexdigest())
    with tempfile.TemporaryDirectory(prefix='idax-activation-') as temporary:
        work = Path(temporary)
        source, lease = work / 'source.data', work / 'source.lease'
        expected = bytes(range(256)) * 16
        source.write_bytes(b'\0' * 4096 + expected)
        lease.touch()
        marker, report = work / 'inject', output / 'injection.json'
        socket = work / 'qmp.sock'
        command = [str(qemu), '-machine', 'q35,accel=kvm', '-cpu', 'host', '-smp', '1',
            '-m', '128', '-S', '-display', 'none', '-nodefaults', '-no-user-config',
            '-device', 'incremental-dax', '-qmp', f'unix:{socket},server=on,wait=off']
        env = dict(os.environ, LD_PRELOAD=str(helper),
            IDAX_ACTIVATION_FAULT_MARKER=str(marker), IDAX_ACTIVATION_FAULT_REPORT=str(report))
        client = None
        with (output / 'qemu.log').open('w') as log:
            process = subprocess.Popen(command, env=env, stdout=log, stderr=subprocess.STDOUT)
            try:
                deadline = time.monotonic() + 30
                while not socket.exists():
                    if process.poll() is not None:
                        raise RuntimeError((output / 'qemu.log').read_text())
                    if time.monotonic() >= deadline:
                        raise TimeoutError('QMP startup')
                    time.sleep(.05)
                client = QMP(socket)
                assert not client.execute('query-status')['running']
                with source.open('rb') as data, lease.open('r+b') as lock:
                    fcntl.flock(lock, fcntl.LOCK_SH)
                    client.execute('getfd', {'fdname': 'test-source'}, data.fileno())
                    client.execute('getfd', {'fdname': 'test-lease'}, lock.fileno())
                    prepared = client.execute('x-idax-prepare-ranges', dict(layer=1,
                        fdname='test-source', **{'lease-fdname': 'test-lease'},
                        ranges=[dict(index=0, generation=1, offset=4096, length=4096,
                                     **{'file-offset': 4096})]))
                assert len(prepared) == 1 and prepared[0]['prepared'] and not prepared[0]['ready']
                source.chmod(0o444)
                with source.open('rb') as data:
                    os.fsync(data.fileno())
                meta = source.stat()
                activate = {'layer': 1, 'device-id': meta.st_dev, 'inode': meta.st_ino}
                marker.touch()
                try:
                    client.execute('x-idax-activate', activate)
                except QMPError as error:
                    result['injected_error'] = str(error)
                    assert 'activate prepared mapping' in str(error)
                else:
                    raise AssertionError('injected activation unexpectedly succeeded')
                injected = json.loads(report.read_text())
                assert injected['errno'] == 12 and injected['length'] == 4096
                target = injected['target']
                placeholder = mapped_at(process.pid, target, 4096)
                assert placeholder['permissions'] == 'r--p' and placeholder['inode'] == 0
                assert read_memory(process.pid, target, 4096) == b'\0' * 4096
                pending = client.execute('x-query-idax', {'include-retired': True})
                assert len(pending) == 1 and pending[0]['prepared'] and not pending[0]['ready']
                active = client.execute('x-idax-activate', activate)
                assert len(active) == 1 and active[0]['ready'] and not active[0]['prepared']
                assert active[0]['generation'] == 1
                restored = mapped_at(process.pid, target, 4096)
                assert restored['permissions'] == 'r--s' and restored['inode'] == meta.st_ino
                assert read_memory(process.pid, target, 4096) == expected
                assert not client.execute('query-status')['running']
                result.update(result='PASS', guest_started=False, placeholder=placeholder,
                    pending=pending, active=active, restored=restored,
                    data_sha256=hashlib.sha256(expected).hexdigest())
                client.execute('quit')
                process.wait(timeout=10)
            finally:
                if client:
                    client.close()
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=10)
    (output / 'summary.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result), flush=True)


if __name__ == '__main__':
    main()
