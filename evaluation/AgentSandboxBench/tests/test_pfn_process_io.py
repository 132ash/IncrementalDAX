"""Exercise publication consistency and PFN attribution without VMs or probes."""
from concurrent.futures import ThreadPoolExecutor
import copy
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from guest_memory_collector import BOUNDARY_FIELDS, sample_boundary_memory
from host_provider_cache import account_observed_provider, MAGIC, UNKNOWN
from host_ram_capture import ram_address, slots_for_ram, validate_slots
from kernel_cache_metadata import HEADER, PRESENT, RECORD
from pfn_process_io import CONTROL, DeviceRound, PublicationReader, REQUEST


def metadata(tag=2):
    return HEADER.pack(b'ASBCACH1', 1, 4096, 1 << 21, 1, tag >> 1,
                       0, 0, 0, 0, 0, 0, 0) + RECORD.pack(1, tag)


class PfnProcessIOTests(unittest.TestCase):
    def test_ram_slots_follow_guest_iomem_and_reject_failed_registration(self):
        iomem = '00001000-00002fff : System RAM\n00003000-00003fff : reserved\n'
        raw = '7\t0\t1000\t2000\t100000\t0\n7\t1\t3000\t1000\t200000\t0\n'
        slots = slots_for_ram(raw, 7, iomem)
        self.assertEqual(slots, [{'guest': 4096, 'size': 8192, 'host': 0x100000}])
        self.assertEqual(ram_address(2, slots), 0x101000)
        with self.assertRaises(AssertionError):
            slots_for_ram(raw.replace('100000\t0', '100000\t-1'), 7, iomem)
        with self.assertRaises(RuntimeError):
            validate_slots([slots[0], dict(guest=8192, size=4096, host=0x300000)])

    def test_entries_require_every_guest_pfn_inside_attested_ram(self):
        values = [(dict(guest=4096, host=0, size=8192), np.array([100, 101], dtype='<u8')),
                  (dict(guest=16384, host=8192, size=4096), np.array([104], dtype='<u8'))]
        result = PublicationReader._entries(np.array([1, 4], dtype='<u8'), values)
        self.assertEqual(result.tolist(), [100, 104])
        with self.assertRaises(ValueError):
            PublicationReader._entries(np.array([3], dtype='<u8'), values)

    def test_publication_is_accepted_only_after_header_recheck(self):
        raw = metadata()
        stable = CONTROL.pack(1, 2, len(raw), 10, 20, 30, 40, 50, 60)
        changed = CONTROL.pack(1, 4, len(raw), 11, 21, 31, 41, 51, 61)
        reader = PublicationReader.__new__(PublicationReader)
        reader.request = 0
        reader.addresses = [0]
        reader.bootstrap = dict(capacity_bytes=len(raw))
        with tempfile.TemporaryFile() as memory:
            reader.memory = memory
            reader._read = Mock(side_effect=[stable, raw, changed, changed, raw, changed])
            with patch('pfn_process_io.time.sleep'):
                result, receipt = reader._snapshot()
            self.assertEqual(result, raw)
            self.assertEqual(receipt['publication'], 2)
            self.assertEqual(reader._read.call_count, 6)
            memory.seek(REQUEST)
            self.assertEqual(struct.unpack('<Q', memory.read(8))[0], 1)

    def test_provider_and_snapshot_pfns_are_deduplicated_and_lifetimes_checked(self):
        slot = (MAGIC, 2, 0, 4096, 0, 4096, 3, 0)
        pieces = [(2, i * 512) for i in range(8)]
        row = dict(name='slot', before=slot, after=slot, first_address=0,
                   pagemap=[PRESENT | 100], segments=dict(schema=1, unit_bytes=512,
                                                        before=pieces, after=pieces))
        first = dict(rows=[row])
        host = [(1, 0, 0, 0)]
        direct = [(1, 0, PRESENT | 100, PRESENT | 100)]
        lower = [(1, UNKNOWN, 0, 0)]
        current = set()
        result, pfns = account_observed_provider(metadata(), metadata(), host, direct,
                                                 lower, first, copy.deepcopy(first),
                                                 current_pfns=current)
        self.assertEqual(pfns, {100})
        self.assertEqual(current, {100})
        self.assertEqual(result['host_four_segment_current_union_bytes'], 4096)
        changed, pfns = account_observed_provider(metadata(), metadata(4), host, direct,
                                                  lower, first, copy.deepcopy(first))
        self.assertEqual(pfns, set())
        self.assertEqual(changed['host_four_segment_unconfirmed_guest_capacity_bytes'], 4096)

    def test_shared_round_takes_one_provider_frame_per_barrier(self):
        provider = Mock()
        provider.snapshot.side_effect = [dict(frame=0), dict(frame=1)]
        group = DeviceRound(provider, ['one', 'two'])
        with ThreadPoolExecutor(2) as pool:
            for index in range(2):
                futures = [pool.submit(group.frame, role, index) for role in ('one', 'two')]
                self.assertEqual([f.result(timeout=2) for f in futures], [dict(frame=index)] * 2)
        self.assertEqual(provider.snapshot.call_count, 2)

    def test_cleanup_releases_all_handles_and_is_idempotent(self):
        reader = PublicationReader.__new__(PublicationReader)
        reader._closed = False
        reader.backend, reader.pm = Mock(), Mock()
        reader.backend.close.side_effect = ValueError('detach failed')
        with self.assertRaises(ExceptionGroup):
            reader.close()
        reader.pm.close.assert_called_once_with()
        reader.close()
        reader.pm.close.assert_called_once_with()

    def test_merged_memory_boundary_preserves_fields_and_phase_protocol(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            meminfo = root / 'meminfo'
            meminfo.write_text(''.join(f'{name}: {n + 1} kB\n' for n, name in enumerate(BOUNDARY_FIELDS)))
            phase, output = root / 'phase', root / 'memory.tsv'
            sample_boundary_memory('before', '001', str(output), str(phase), str(meminfo), 'sid', 'branch', 'segment')
            self.assertEqual(phase.read_text(), 'running\tsegment\t001\n')
            fields = output.read_text().strip().split('\t')
            self.assertEqual(fields[1:6], ['before', 'sid', 'branch', 'segment', '001'])
            self.assertEqual(list(map(int, fields[6:])), list(range(1, len(BOUNDARY_FIELDS) + 1)))
            sample_boundary_memory('complete', '999', str(output), str(phase), str(meminfo), 'sid', 'branch', 'segment')
            self.assertEqual(phase.read_text(), 'waiting\tsegment\t999\n')


if __name__ == '__main__':
    unittest.main()
