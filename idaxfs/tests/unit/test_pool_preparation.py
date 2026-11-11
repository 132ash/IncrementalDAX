"""Range authorization and bounded preparation against a real tmpfs object."""
from pathlib import Path
import os
import sys
import tempfile
import unittest
from unittest.mock import patch
ROOT = next(p for p in Path(__file__).resolve().parents if (p/'Cargo.toml').is_file())
sys.path.insert(0, str(ROOT/'linux/qemu'))
from pool import Pool, preparation_batches, PREPARE_LIMIT
from bindings import BindingManager

class PoolPreparationTests(unittest.TestCase):
    def test_sparse_creation_and_failed_resize_cleanup(self):
        with tempfile.TemporaryDirectory(dir='/dev/shm') as directory:
            with patch('pool.os.ftruncate', side_effect=OSError('injected resize failure')):
                before=set(Path('/proc/self/fd').iterdir())
                with self.assertRaises(OSError):
                    Pool(1<<30, directory)
                self.assertEqual(set(Path('/proc/self/fd').iterdir()),before)
            self.assertEqual(list(Path(directory).iterdir()),[])
            pool=Pool(1<<30, directory)
            try:
                self.assertEqual(pool.path.stat().st_size,1<<30)
                self.assertEqual(os.fstat(pool.fd).st_blocks,0)
            finally:
                pool.close()
            for length in (0,-4096,1,True):
                with self.assertRaises(ValueError):
                    Pool(length,directory)
            self.assertEqual(list(Path(directory).iterdir()),[])

    def test_pool_alignment_preserves_live_ranges(self):
        manager = object.__new__(BindingManager)
        manager.capacity = 4 << 30
        records = [dict(index=0,offset=0,length=98304),
                   dict(index=1,offset=4<<20,length=4096)]
        index,offset = manager._allocate(2<<20, records, alignment=2<<20)
        self.assertEqual((index,offset),(2,2<<20))
        index,offset = manager._allocate(3<<20, records, alignment=2<<20)
        self.assertEqual((index,offset),(2,6<<20))
    def test_union_and_batch_bound(self):
        batches = preparation_batches([(4096,4096),(0,8192),(8192,32<<20)],64<<20)
        self.assertEqual(sum(r['length'] for b in batches for r in b),(32<<20)+8192)
        self.assertTrue(all(sum(r['length'] for r in b)<=PREPARE_LIMIT for b in batches))
        self.assertEqual(batches[0],[dict(offset=0,length=PREPARE_LIMIT)])

    def test_unaligned_large_range_keeps_interior_huge_pages_whole(self):
        batches = preparation_batches([(4096, 40 << 20)], 64 << 20)
        self.assertEqual(sum(r['length'] for b in batches for r in b), 40 << 20)
        self.assertEqual(batches[0], [dict(offset=4096, length=(16 << 20)-4096)])
        self.assertEqual(batches[1], [dict(offset=16 << 20, length=16 << 20)])

    def test_reject_complete_invalid_request(self):
        for ranges in ([],[(0,0)],[(1,4096)],[(0,4097)],[(-4096,4096)],
                       [(0,4096),(8192,4096)],[(True,4096)],[(0,1<<64)]):
            with self.subTest(ranges=ranges),self.assertRaises(ValueError):
                preparation_batches(ranges,8192)

    def test_identity_before_host_allocation(self):
        pool = Pool(8192)
        self.addCleanup(pool.close)
        class QMP:
            def execute(self, command):
                return [dict(index=7,generation=3,layer=pool.layer,pool=True,writable=True,length=8192)]
        with self.assertRaises(ValueError):
            pool.prepare(QMP(),dict(index=7,generation=2),[(0,4096)],target='host')
        result=pool.prepare(QMP(),dict(index=7,generation=3),[(4096,4096)],target='host')
        self.assertEqual(result['resident_before_bytes'],0)
        self.assertEqual(result['resident_after_bytes'],4096)
        self.assertEqual(pool.path.read_bytes(),bytes(8192))

if __name__=='__main__':unittest.main()
