"""Page-exact intersections, bounded frames and single record lookups."""
from pathlib import Path
import random
import sys
import unittest
from unittest.mock import patch
import ctypes as C
ROOT=Path(__file__).resolve().parents[3]
sys.path[:0]=[str(ROOT/'performance/scripts'),str(ROOT/'benchmarks/support'),str(ROOT/'linux/qemu')]
from demand_catalog_guest import intersect_extents,Batch,Extent
from native_catalog import NativeCatalog


class RangeTests(unittest.TestCase):
    def test_adaptive_range_buffer_preserves_cursor_pages(self):
        source=[dict(logical=n*8192,offset=n*4096,length=4096,binding=1,generation=3) for n in range(9000)]
        capacities=[]
        def ioctl(fd,op,request,mutate):
            capacities.append(request.count)
            start=request.installed
            rows=source[start:start+request.count]
            data=C.cast(request.extents,C.POINTER(Extent))
            for n,row in enumerate(rows):data[n]=Extent(**row)
            request.installed=start+len(rows);request.count=len(rows)
        batch=Batch.__new__(Batch);batch.control=1
        with patch('demand_catalog_guest.fcntl.ioctl',side_effect=ioctl):
            self.assertEqual(batch.ranges(2,2),source)
        self.assertEqual(capacities[:4],[64,256,1024,4096])
        self.assertLessEqual(max(capacities),8192)

    def test_linear_intersection_matches_nested_reference(self):
        rng=random.Random(20261129)
        for case in range(300):
            def intervals(source):
                rows=[];start=rng.randrange(4)
                while start<96:
                    length=min(rng.randrange(1,9),96-start)
                    row=dict(logical=start*4096,length=length*4096)
                    if source:row.update(offset=(4096+start)*4096,binding=rng.randrange(1,4),generation=3)
                    rows.append(row);start+=length+rng.randrange(1,5)
                return rows
            extents=intervals(True);resident=intervals(False)
            expected=[dict(e,logical=b,offset=e['offset']+b-e['logical'],length=end-b)
                for e in extents for r in resident
                for b,end in [(max(e['logical'],r['logical']),min(e['logical']+e['length'],r['logical']+r['length']))] if b<end]
            self.assertEqual(intersect_extents(extents,resident,96*4096),expected,case)

    def test_tail_page_remains_outside_shared_extent(self):
        extent=dict(logical=0,length=4096,offset=0,binding=1,generation=1)
        self.assertEqual(intersect_extents([extent],[dict(logical=0,length=8192)],4097),[extent])

    def test_invalid_ranges_are_rejected(self):
        base=dict(logical=0,length=4096,offset=0,binding=1,generation=1)
        for bad in [dict(base,logical=1),dict(base,length=0),dict(base,length=12288),
                    dict(base,binding=1024),dict(base,generation=0),dict(base,offset=-4096)]:
            with self.subTest(bad=bad),self.assertRaises(ValueError):intersect_extents([bad],[],8192)
        with self.assertRaises(ValueError):intersect_extents([dict(base,logical=4096),base],[],8192)
        with self.assertRaises(ValueError):intersect_extents([base,base],[],8192)

    def test_large_file_is_split_without_losing_coordinates(self):
        extents=[dict(logical=n*8192,length=4096,offset=n*4096,binding=1,generation=3) for n in range(9001)]
        row=dict(ino=19,generation=4,size=9001*8192,extents=extents)
        batches=list(NativeCatalog.batches([row]))
        self.assertTrue(all(len(batch)<=256 and sum(len(r['extents']) for r in batch)<=4096 for batch in batches))
        self.assertEqual([e for b in batches for r in b for e in r['extents']],extents)

    def test_active_looks_up_each_identity_once_and_checks_generation(self):
        class Records:
            calls=[]
            def get(self,ino):
                self.calls.append(ino)
                return dict(ino=ino,generation=3,size=4096,extents=[]) if ino!=2 else None
        guest=type('Guest',(),{'call':lambda self,*a,**k:dict(files=[dict(ino=1,generation=3),dict(ino=2,generation=3),dict(ino=3,generation=4)])})()
        catalog=NativeCatalog(type('Bindings',(),{'guest':guest,'backend':None})())
        catalog.records.close();catalog.records=Records()
        self.assertEqual([r['ino'] for r in catalog.active()],[1])
        self.assertEqual(catalog.records.calls,[1,2,3])

    def test_frozen_identity_reuse_expires_before_next_execution(self):
        guest=type('Guest',(),{})()
        guest.call=lambda *a,**k:dict(files=[dict(ino=1,generation=3)])
        catalog=NativeCatalog(type('Bindings',(),{'guest':guest,'backend':None})())
        catalog.records[1]=dict(ino=1,generation=3,size=4096,extents=[])
        with patch.object(guest,'call',wraps=guest.call) as call:
            with catalog.frozen():
                full=catalog.active()
                self.assertEqual(catalog.active(identities=True),[dict(ino=1,generation=3,size=4096)])
                self.assertEqual(call.call_count,1)
                self.assertIsNone(getattr(catalog.fork(catalog.bindings),'_frozen_identities',None))
            catalog.records[1]=dict(full[0],generation=4)
            self.assertEqual(catalog.active(identities=True),[])
            self.assertEqual(call.call_count,2)
        catalog.records.close()


if __name__=='__main__':unittest.main()
