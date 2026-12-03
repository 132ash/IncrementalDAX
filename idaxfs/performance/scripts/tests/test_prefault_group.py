"""Restore-group bounds, lifetime and cross-process completion ordering."""
import fcntl
import os
from pathlib import Path
import select
import struct
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'linux/qemu'))
from prefault_group import PrefaultGroup, HEADER, ENTRY


class GroupTests(unittest.TestCase):
    def record(self):
        return dict(bindings=[dict(index=3,generation=7,device=1,inode=42,
            offset=0,length=8<<20,**{'file-offset':2<<20})],
            source_policy=dict(enabled=True),
            hot_ranges=[dict(index=3,generation=7,offset=0,length=4<<20)])

    def test_bounds_identity_and_lifetime(self):
        group=PrefaultGroup(self.record())
        fd=group.fd
        try:
            self.assertEqual(group.report()['entries'],3)
            self.assertEqual(group.entries[0],(1,3,7,0,4<<20,1,42,2<<20,0))
            self.assertEqual(group.entries[1][3:5],(0,2<<20))
            self.assertEqual(group.entries[2][3:5],(2<<20,2<<20))
            with self.assertRaises(OSError):os.ftruncate(fd,group.size+1)
            os.pwrite(fd,struct.pack('<Q',1),HEADER.size+64)
            self.assertEqual(group.report()['readahead_completed'],1)
        finally:group.close()
        with self.assertRaises(OSError):os.fstat(fd)
        with PrefaultGroupContext(self.record()) as fresh:
            self.assertEqual(fresh.report()['readahead_completed'],0)

    def test_limit_falls_back_without_a_state_fd(self):
        with patch('prefault_group.LIMIT',2):group=PrefaultGroup(self.record())
        self.assertIsNone(group.fd)
        self.assertFalse(group.report()['enabled'])

    def test_partial_huge_ranges_do_not_expand(self):
        record=self.record()
        record['hot_ranges'][0].update(offset=4096,length=3<<20)
        with PrefaultGroupContext(record) as group:
            self.assertEqual([e[0] for e in group.entries],[1])

    def test_small_disjoint_reads_have_shared_preparation(self):
        record=self.record()
        record['hot_ranges']=[dict(index=3,generation=7,offset=n*131072,length=4096)
                              for n in range(3)]
        with PrefaultGroupContext(record) as group:
            self.assertEqual(len(group.entries),3)
            self.assertEqual([e[4] for e in group.entries],[4096]*3)
            self.assertEqual([e[0] for e in group.entries],[1]*3)

    def test_compact_alias_gaps_remain_unmapped(self):
        record=self.record()
        record['hot_ranges'] += [dict(index=3,generation=7,offset=(31<<30)+n*8192,length=4096)
                                 for n in range(2)]
        with PrefaultGroupContext(record) as group:
            aliases=[r for r in group.ranges if r['offset']>=31<<30]
            self.assertEqual(len(aliases),2)
            self.assertEqual(sum(r['length'] for r in aliases),8192)
            self.assertTrue(all(r['offset']+r['length']<=8<<20 for r in group.parent_ranges))
            aliases=[e for e in group.entries if e[0]==3]
            self.assertEqual(len(aliases),2)
            self.assertEqual(sum(e[4] for e in aliases),8192)
            self.assertTrue(all(e[7]==0 for e in aliases))
            self.assertTrue(all(e[3]+e[4]<=8<<20 for e in group.entries if e[0]!=3))

    def test_completion_visible_only_after_process_lock_release(self):
        with PrefaultGroupContext(self.record()) as group:
            ready_r,ready_w=os.pipe()
            fcntl.lockf(group.fd,fcntl.LOCK_EX)
            pid=os.fork()
            if pid==0:
                try:
                    os.close(ready_r)
                    os.write(ready_w,b'waiting')
                    fcntl.lockf(group.fd,fcntl.LOCK_EX)
                    os.pwrite(group.fd,struct.pack('<Q',1),HEADER.size+64)
                    fcntl.lockf(group.fd,fcntl.LOCK_UN)
                    os.write(ready_w,b'done')
                    os._exit(0)
                except BaseException:os._exit(1)
            os.close(ready_w)
            try:
                self.assertEqual(os.read(ready_r,7),b'waiting')
                self.assertFalse(select.select([ready_r],[],[],.02)[0])
                self.assertEqual(group.report()['readahead_completed'],0)
                fcntl.lockf(group.fd,fcntl.LOCK_UN)
                self.assertEqual(os.read(ready_r,4),b'done')
                self.assertEqual(group.report()['readahead_completed'],1)
            finally:
                fcntl.lockf(group.fd,fcntl.LOCK_UN)
                os.close(ready_r)
                self.assertEqual(os.waitpid(pid,0)[1],0)


class PrefaultGroupContext(PrefaultGroup):
    def __enter__(self):return self
    def __exit__(self,*unused):self.close()
