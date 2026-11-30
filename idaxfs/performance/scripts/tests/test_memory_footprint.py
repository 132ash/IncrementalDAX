"""Coordinate overlap, independent catalog generations and source-window safety."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
sys.path[:0]=[str(Path(__file__).resolve().parents[1]),str(Path(__file__).resolve().parents[3]/'linux/qemu')]
from memory_footprint import cache_coordinates,merge_intervals,source_access_trace
from compact_catalog import CompactRecords

class FootprintTests(unittest.TestCase):
    def test_trace_union_keeps_kinds_and_generations_independent(self):
        trace="\n".join([
            "task: idax_native_access: kind=1 binding=4 generation=7 offset=0 length=8192",
            "task: idax_native_access: kind=1 binding=4 generation=7 offset=4096 length=8192",
            "task: idax_native_access: kind=1 binding=4 generation=8 offset=0 length=4096",
            "task: idax_native_access: kind=3 binding=4 generation=7 offset=0 length=16384"])
        value=source_access_trace(trace)
        self.assertEqual(value['events'],4)
        self.assertEqual(value['bytes_by_kind'],{'1':16384,'2':0,'3':16384})
    def test_source_intersection_clips_partial_and_private_pages(self):
        layouts=[dict(ino=9,extents=[dict(logical=0,physical=65536,length=16384)])]
        observed=dict(files=[dict(ino=9,ranges=[dict(logical=0,length=16384)])])
        sources=[dict(logical=65536,length=8192,offset=4096,device=1,inode=2,generation=3),
                 dict(logical=65536+8192,length=2048,offset=0,device=1,inode=4,generation=3)]
        result=cache_coordinates(observed,layouts,sources)
        self.assertEqual(result,[dict(device=1,inode=2,generation=3,offset=4096,length=8192)])
    def test_duplicate_cache_is_union_of_overlapping_ranges(self):
        rows=merge_intervals([(0,8192),(4096,12288),(0,8192),(16384,20480)])
        self.assertEqual(rows,[[0,12288],[16384,20480]])
    def test_catalog_clone_preserves_snapshot_after_parent_update(self):
        with tempfile.TemporaryDirectory() as directory:
            records=CompactRecords(directory)
            records[5]=dict(ino=5,generation=2,size=4096,extents=[dict(logical=0,offset=8192,length=4096,binding=1,generation=7)])
            records.freeze();child=records.clone()
            records[5]=dict(ino=5,generation=3,size=0,extents=[])
            self.assertEqual(child[5]['size'],4096)
            loaded=CompactRecords.open(Path(directory)/'catalog.v1')
            self.assertEqual(loaded[5],child[5]);records.close()
            self.assertEqual(child[5]['generation'],2)
            child.close();loaded.close()
    def test_catalog_rejects_corrupt_version(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'catalog.v1';path.write_bytes(b'wrong-version'+bytes(80))
            with self.assertRaises(ValueError):CompactRecords.open(path)

class RegistrationTests(unittest.TestCase):
    def test_restore_heat_requires_complete_device_coverage(self):
        from native_memory import validate_registration
        hot=[dict(index=2,generation=8,offset=4096,length=8192)]
        valid=dict(ranges=[dict(offset=0,length=8192),dict(offset=8192,length=8192)])
        self.assertTrue(validate_registration(hot,valid)['covered'])
        with self.assertRaises(ValueError):
            validate_registration(hot,dict(ranges=[dict(offset=0,length=8192)]))

class ReclaimTests(unittest.TestCase):
    def test_reclaim_preserves_live_mapping_and_immutable_bytes(self):
        import mmap
        from types import SimpleNamespace
        from source_cache import SourceCache,residency
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);path=root/'base.data'
            with path.open('wb') as stream:
                for n in range(12):stream.write(bytes([65+n])*(1<<20))
                stream.flush();os.fsync(stream.fileno())
            path.chmod(0o444)
            session=SimpleNamespace(work=root,packed=root,guest=SimpleNamespace(vm=SimpleNamespace(
                process=SimpleNamespace(pid=os.getpid(),poll=lambda:None))))
            with path.open('rb') as stream,mmap.mmap(stream.fileno(),0,access=mmap.ACCESS_COPY) as view:
                view.madvise(mmap.MADV_RANDOM)
                self.assertEqual(view[0],65)
                cache=SourceCache([session])
                limited=cache.reclaim(limit=4<<20)
                self.assertTrue(limited['budget_exhausted'])
                self.assertGreaterEqual(limited['released_bytes'],2<<20)
                result=cache.reclaim()
                self.assertGreaterEqual(result['released_bytes'],4<<20)
                self.assertGreaterEqual(result['sources'][0]['protected_bytes'],2<<20)
                self.assertEqual(view[:4096],b'A'*4096)
                self.assertEqual(view[11<<20:(11<<20)+4096],b'L'*4096)
