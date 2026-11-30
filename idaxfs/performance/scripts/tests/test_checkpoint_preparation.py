"""Bounded metadata preparation, publication invalidation and cancellation."""
import copy
from pathlib import Path
import sys
import time
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'linux/qemu'))
from checkpoint_prepare import Preparation


class Records(dict):
    def identity(self,ino,with_count=False):
        row=self.get(ino)
        if row is None:return None
        return dict(ino=ino,generation=row['generation'],size=row['size'],extent_count=len(row['extents']))
    def get(self,key,default=None):return copy.deepcopy(super().get(key,default))


def record(ino,count=1,generation=1,offset=4096):
    return dict(ino=ino,generation=generation,size=count*4096,extents=[
        dict(logical=n*4096,offset=offset+n*4096,length=4096,binding=1,generation=2) for n in range(count)])


class PreparationTests(unittest.TestCase):
    def test_same_identity_changed_layout_requires_invalidation(self):
        rows=Records({1:record(1),2:record(2)})
        p=Preparation(rows,'sync');p.offer([rows.identity(1),rows.identity(2)]);p.run_sync()
        self.assertEqual(p.get(rows.identity(1)),rows[1])
        p.invalidate([dict(ino=1)])
        rows[1]=record(1,offset=1<<20)
        self.assertEqual(p.get(rows.identity(1)),rows[1])
        self.assertEqual(p.get(rows.identity(2)),rows[2])
        self.assertEqual(p.counters['invalidated'],1)
        p.close();self.assertEqual(p.report()['retained_bytes'],0)

    def test_queue_memory_cpu_and_duplicate_bounds(self):
        rows=Records({n:record(n,64) for n in range(1500)})
        p=Preparation(rows,'sync')
        p.offer([dict(ino=n,generation=1) for n in range(1500)])
        p.offer([dict(ino=n,generation=1) for n in range(1024)])
        self.assertEqual(len(p.queue),1024);self.assertEqual(p.counters['overflow'],476)
        self.assertEqual(p.counters['duplicates'],1024)
        while p.queue:
            p.window=time.monotonic_ns()-1_000_000_001;p.run_sync()
        self.assertLessEqual(p.counters['retained_peak_bytes'],4<<20)
        self.assertLessEqual(p.counters['max_window_cpu_ns'],10_000_000)
        self.assertGreater(p.counters['evicted'],0)
        p.close();self.assertFalse(p.report()['worker_alive'])

    def test_early_arrival_cancel_and_stale_generation(self):
        rows=Records({n:record(n,8) for n in range(1000)})
        p=Preparation(rows,'runtime');p.offer([dict(ino=n,generation=1) for n in range(1000)])
        rows[5]=record(5,generation=2)
        p.start();time.sleep(.002);p.pause()
        self.assertIsNone(p.thread)
        p.window=time.monotonic_ns()-1_000_000_001;p.run_sync()
        self.assertGreater(p.counters['abandoned'],0)
        self.assertEqual(p.get(dict(ino=5,generation=2)),rows[5])
        p.close();self.assertEqual(len(p.queue),0)

    def test_record_only_and_fragmented_record_fallback(self):
        rows=Records({1:record(1,65)})
        p=Preparation(rows,'record');p.offer([rows.identity(1)]);p.start()
        self.assertIsNone(p.thread);self.assertEqual(p.counters['cpu_ns'],0)
        p.mode='sync';p.run_sync()
        self.assertEqual(p.counters['large_records'],1)
        self.assertEqual(p.get(rows.identity(1)),rows[1]);p.close()


if __name__=='__main__':unittest.main()
