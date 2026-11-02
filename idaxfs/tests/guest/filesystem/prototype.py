#!/usr/bin/env python3
"""Deterministic real-OverlayBD/NBD persistence and recovery checks (no VM)."""
import argparse
import json
import mmap
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import time

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())
sys.path.insert(0, str(ROOT / 'linux/qemu'))
from overlaybd import OverlayService, OverlayCheckpoint
from staging import StagedUpper
from bindings import CAPACITY


def receive(connection, length):
    data = bytearray()
    while len(data) < length:
        part = connection.recv(length - len(data))
        if not part:
            raise EOFError('short NBD response')
        data.extend(part)
    return bytes(data)


class NBD:
    def __init__(self, path):
        self.socket = socket.socket(socket.AF_UNIX)
        self.socket.settimeout(30)
        self.socket.connect(str(path))
        header = receive(self.socket, 152)
        assert header[:8] == b'NBDMAGIC'
        self.sequence = 0

    def request(self, command, offset=0, data=b'', length=0, fua=False, error=False):
        self.sequence += 1
        count = len(data) if command == 1 else length
        self.socket.sendall(struct.pack('!IHHQQI', 0x25609513, int(fua), command,
            self.sequence, offset, count) + data)
        magic, code, handle = struct.unpack('!IIQ', receive(self.socket, 16))
        assert magic == 0x67446698 and handle == self.sequence
        assert bool(code) == error, (command, code)
        return receive(self.socket, count) if command == 0 and not code else b''

    def close(self):
        self.socket.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', default='basic', choices=('basic', 'kasan', 'kcsan'),
                        help='accepted for suite consistency; this storage test runs on the host')
    parser.add_argument('--validation-dir', type=Path, default=ROOT / 'results/guest-filesystem/prototype')
    args = parser.parse_args()
    args.validation_dir.mkdir(parents=True, exist_ok=True)
    work = ROOT / 'runtime/runs' / f'a14-proto-{time.time_ns()}'
    work.mkdir()
    service = nbd = stage = None
    try:
        service = OverlayService(ROOT / 'target/debug/idax-overlaybd', work / 'service', 32 * 4096)
        nbd = NBD(service.data)
        nbd.request(1, 4096, b'A' * 4096)
        nbd.request(3)
        first = service.call('status')
        stage = StagedUpper(service, budget=4096)
        nbd.request(1, 4096, b'B' * 4096, fua=True)
        second = stage.finalize()
        assert stage.metrics['peak_locked_bytes'] == 4096
        stage.close(); stage = None
        assert first['pages'][0]['offset'] == second['pages'][0]['offset']
        assert nbd.request(0, 4096, length=4096) == b'B' * 4096
        # Aligned direct I/O bypasses the service and its buffered read path.
        fd = os.open(second['path'], os.O_RDONLY | os.O_DIRECT)
        try:
            with mmap.mmap(-1, 4096) as aligned:
                assert os.preadv(fd, [aligned], second['pages'][0]['offset']) == 4096
                assert aligned[:] == b'B' * 4096
        finally:
            os.close(fd)
        limited = StagedUpper(service, budget=0, strict=True)
        try:
            try:
                limited.finalize()
            except ValueError as error:
                assert 'budget exhausted' in str(error)
            else:
                raise AssertionError('warmup budget was not enforced')
        finally:
            limited.close()
        nbd.request(1, 4096, b'B' * 4096, fua=True)  # pre-seal rejection remains writable
        nbd.request(1, 512, b'C' * 512, error=True)
        nbd.close(); nbd = None
        service.close(); service = None
        service = OverlayService(ROOT / 'target/debug/idax-overlaybd', work / 'service', 32 * 4096)
        nbd = NBD(service.data)
        assert nbd.request(0, 4096, length=4096) == b'B' * 4096
        recovered = service.call('status')
        assert recovered['identity'] == second['identity']
        assert recovered['sequence'] > second['sequence']
        nbd.request(1, 0, b'\0' * 4096, fua=True)
        final = service.call('status')
        prepared = service.call('prepare', epoch=2)
        assert service.call('prepare', epoch=2) == prepared
        assert service.call('status')['identity'] == final['identity']
        before = Path(final['path']).read_bytes()
        sealed = service.call('seal', epoch=1, sequence=final['sequence'])
        assert sealed['body_copy_bytes'] == 0
        assert Path(sealed['path']).read_bytes()[:len(before)] == before
        nbd.request(1, 4096, b'X' * 4096, error=True)
        nbd.close(); nbd = None
        service.close(); service = None
        service = OverlayService(ROOT / 'target/debug/idax-overlaybd', work / 'service', 32 * 4096)
        assert service.call('seal', epoch=1, sequence=final['sequence']) == sealed
        fresh = service.call('rotate', epoch=2)
        assert fresh == prepared
        assert service.call('rotate', epoch=2) == fresh
        assert service.call('seal', epoch=1, sequence=final['sequence']) == sealed
        assert fresh['identity']['inode'] != final['identity']['inode']
        output = work / 'independent.raw'
        subprocess.run([str(ROOT / 'target/debug/comparison-overlaybd-fixture'), 'unpack',
            str(output), sealed['path']], check=True)
        expected = bytearray(32 * 4096); expected[4096:8192] = b'B' * 4096
        assert output.read_bytes() == expected
        # No changes need no new data layer or catalog root. The control path
        # may query capacity, but must not issue any binding mutation.
        class EmptyQMP:
            def execute(self, operation, arguments=None):
                assert operation == 'x-query-idax', operation
                return []
        controller = OverlayCheckpoint(work / 'empty', EmptyQMP(), work / 'unused-catalog',
            ROOT / 'target/debug/idax-control', os.getpid(), service)
        empty_before = service.call('status')
        size = Path(empty_before['path']).stat().st_size
        txn = controller.begin(3, 'existing-root', empty_before['path'], [])
        empty = controller.commit(txn)
        assert empty['empty'] and not empty['extents'] and empty['sealed_layer'] == 0
        assert controller.commit(txn) == empty
        assert controller.activate_next(txn) == empty_before['identity']
        controller.finish(3)
        assert service.call('status') == empty_before
        assert Path(empty_before['path']).stat().st_size == size
        assert not (work / 'service/epoch-3').exists()
        nbd = NBD(service.data)
        nbd.request(1, 0, b'C' * 4096, fua=True)
        active = service.call('status')
        class FullQMP:
            def execute(self, operation, arguments=None):
                assert operation == 'x-query-idax'
                return [dict(index=0, offset=0, length=CAPACITY, ready=True, generation=1)]
        full = OverlayCheckpoint(work / 'full', FullQMP(), work / 'unused-catalog',
            ROOT / 'target/debug/idax-control', os.getpid(), service)
        try:
            full.begin(4, 'existing-root', active['path'], active['pages'])
        except ValueError as error:
            assert 'capacity exhausted' in str(error)
        else:
            raise AssertionError('DAX capacity reservation did not fail before seal')
        assert service.call('status')['sealed'] is None
        nbd.request(1, 0, b'D' * 4096, fua=True)
        assert not (work / 'service/epoch-3').exists()
        nbd.close(); nbd = None
        history = [sealed['path']]
        tails = []
        # Twenty rotations with one changed page. Each active upper has no
        # lower stack; independently merge all layers only for final checking.
        for epoch in range(2, 22):
            nbd = NBD(service.data)
            nbd.request(1, 0, bytes([epoch]) * 4096, fua=True)
            nbd.close(); nbd = None
            state = service.call('status')
            assert len(state['pages']) == 1
            service.call('prepare', epoch=epoch + 1)
            layer = service.call('seal', epoch=epoch, sequence=state['sequence'])
            assert layer['body_copy_bytes'] == 0
            tails.append(layer['index_trailer_bytes'])
            history.append(layer['path'])
            service.call('rotate', epoch=epoch + 1)
        assert len(set(tails)) == 1, tails
        subprocess.run([str(ROOT / 'target/debug/comparison-overlaybd-fixture'), 'unpack',
            str(output), *history], check=True)
        expected[:4096] = bytes([21]) * 4096
        assert output.read_bytes() == expected
        (args.validation_dir / 'summary.json').write_text(json.dumps(dict(result='PASS',
            direct_io_persistence=True, active_service_restart=True, sealed_service_restart=True,
            old_writer_rejected=True, epoch_rotation_idempotent=True,
            next_upper_reserved_before_seal=True, replay_after_rotate=True, empty_delta_reuses_root=True,
            capacity_rejected_before_seal=True,
            fixed_delta_rotations=20, fixed_delta_index_trailer_bytes=tails[0],
            same_inode=True, same_payload_offset=True, body_copy_bytes=0,
            independent_overlaybd_reader=True, work=str(work)), indent=2) + '\n')
        print('A14_PROTOTYPE_PASS')
    finally:
        if stage:
            stage.close()
        if nbd:
            nbd.close()
        if service:
            service.close()


if __name__ == '__main__':
    main()
