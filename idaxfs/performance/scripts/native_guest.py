#!/usr/bin/env python3
"""E1 ordinary ext4 guest; comparisons use explicit bytes outside timing."""
import json
import mmap
import os
from pathlib import Path
import subprocess
import sys
sys.path.insert(0, '/host/benchmarks/support')
from control_channel import guest_channel


def expected(step):
    data = bytearray(6 * 4096)
    for i in range(1, step + 1):
        data[i*4096:(i+1)*4096] = bytes([0x20 + i]) * 4096
    data[:4096] = bytes([0x20 + step]) * 4096 if step else bytes(4096)
    return data


def check_sync(path, step):
    actual = path.read_bytes()
    if actual != expected(step):
        raise RuntimeError(f'byte comparison failed after sync step {step}')
    return dict(step=step, bytes=len(actual), byte_readback='PASS')


def sync_step(path, step):
    if step == 1:
        path.write_bytes(bytes(6 * 4096))
        with path.open('rb') as stream:
            os.fsync(stream.fileno())
        fd = os.open(path.parent, os.O_DIRECTORY)
        os.fsync(fd)
        os.close(fd)
    fd = os.open(path, os.O_RDWR | (os.O_DSYNC if step == 3 else 0))
    value = bytes([0x20 + step]) * 4096
    try:
        if step <= 3:
            assert os.pwrite(fd, value, 0) == 4096
            assert os.pwrite(fd, value, step * 4096) == 4096
            if step == 1:
                os.fsync(fd)
            elif step == 2:
                os.fdatasync(fd)
        else:
            with mmap.mmap(fd, 6 * 4096, flags=mmap.MAP_SHARED,
                           prot=mmap.PROT_READ | mmap.PROT_WRITE) as mapping:
                initial = b'\x71' * 4096 if step == 5 else value
                mapping[:4096] = initial
                mapping[step*4096:(step+1)*4096] = initial
                mapping.flush()
                if step == 5:
                    # Re-dirty the same PTE after MS_SYNC, then persist by fsync.
                    mapping[:4096] = value
                    mapping[step*4096:(step+1)*4096] = value
                    os.fsync(fd)
    finally:
        os.close(fd)
    return check_sync(path, step)


def main():
    root = Path('/mnt/native-e1')
    root.mkdir(exist_ok=True)
    subprocess.run(['mount', '-t', 'ext4', '-o', 'noatime', '/dev/vdb', str(root)], check=True)
    channel = guest_channel()
    channel.send('READY', dict(kernel=os.uname().release,
        mount=[s for s in Path('/proc/mounts').read_text().splitlines() if str(root) in s]))
    while True:
        request = channel.receive('COMMAND')
        op = request['operation']
        if op == 'fill':
            with (root / 'io-probe').open('wb') as stream:
                data = b'Q' * (1 << 20)
                for _ in range(256):
                    stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            result = dict(bytes=256 << 20)
        elif op == 'probe':
            before = list(map(int, Path('/sys/block/vdb/stat').read_text().split()))
            process = subprocess.run(['/host/build/native-io-probe', str(root / 'io-probe'),
                *map(str, request['arguments'])], check=True, capture_output=True, text=True, env=dict(os.environ, IDAX_PROBE_PIN="1"))
            result = json.loads(process.stdout)
            after = list(map(int, Path('/sys/block/vdb/stat').read_text().split()))
            result['block_delta'] = [b-a for a, b in zip(before, after)]
        elif op == 'sync':
            result = sync_step(root / 'synced', request['step'])
        elif op == 'check':
            result = check_sync(root / 'synced', request['step'])
        elif op == 'stop':
            subprocess.run(['umount', str(root)], check=True)
            channel.send('RESULT', dict(stopped=True))
            return
        else:
            raise ValueError(op)
        channel.send('RESULT', result)


if __name__ == '__main__':
    main()
