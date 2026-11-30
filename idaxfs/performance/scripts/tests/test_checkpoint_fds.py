"""Eligibility, descriptor ownership and layout retry behavior."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[3]
sys.path[:0]=[str(ROOT/'performance/scripts'),str(ROOT/'benchmarks/support')]
import demand_catalog_guest as catalog_fds


class CollectionTests(unittest.TestCase):
    def setUp(self):
        self.directory=tempfile.TemporaryDirectory();self.root=Path(self.directory.name)
        self.rows=[];self.paths={};self.opened=[]
        owner=self
        class Batch:
            def __init__(self,root):pass
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def changes(self):return owner.rows
            def open(self,row):
                if row['ino'] not in owner.paths:raise OSError(116,'stale')
                fd=os.open(owner.paths[row['ino']],os.O_RDONLY);owner.opened.append(fd);return fd
        self.batch=patch.object(catalog_fds,'Batch',Batch);self.batch.start()
        self.layout=patch.object(catalog_fds,'layout_fd',side_effect=lambda fd,size:
            dict(extents=[dict(logical=0,physical=4096,length=size//4096*4096)],fiemap_calls=1))
        self.query=self.layout.start()

    def tearDown(self):
        self.layout.stop();self.batch.stop();self.directory.cleanup()

    def file(self,size,generation=3):
        path=self.root/str(len(self.rows));path.write_bytes(b'Q'*size)
        ino=path.stat().st_ino;self.paths[ino]=path
        row=dict(ino=ino,generation=generation,first=0,last=1);self.rows.append(row)
        return row

    def test_168_ordinary_small_files_need_no_fiemap(self):
        for n in range(168):self.file(16384)
        value=catalog_fds.collect_changes(self.root,524288,[])
        self.assertEqual(value['fiemap_calls'],0);self.assertEqual(value['skipped_small'],168)
        self.assertEqual([r['size'] for r in value['files']],[16384]*168)
        self.assertTrue(all(not r['extents'] for r in value['files']))
        for fd in self.opened:
            with self.assertRaises(OSError):os.fstat(fd)

    def test_threshold_training_generation_and_stale_identity(self):
        low=self.file(524287);edge=self.file(524288);trained=self.file(16384)
        replaced=self.file(16384,generation=4);self.rows.append(dict(ino=0,generation=1))
        keys=sorted([trained['ino']<<32|3,replaced['ino']<<32|3])
        value=catalog_fds.collect_changes(self.root,524288,keys)
        self.assertEqual(value['fiemap_calls'],2)
        self.assertEqual([bool(r['extents']) for r in value['files']],[False,True,True,False,False])
        self.assertEqual(value['files'][-1]['size'],0)

    def test_grow_shrink_and_layout_failure_keep_handles_closed(self):
        row=self.file(16384);path=self.paths[row['ino']]
        for size,queries in [(1<<20,1),(16384,0),(0,0)]:
            with path.open('r+b') as stream:stream.truncate(size)
            value=catalog_fds.collect_changes(self.root,524288,[])
            self.assertEqual(value['fiemap_calls'],queries)
            self.assertEqual(value['files'][0]['size'],size)
        with path.open('r+b') as stream:stream.truncate(1<<20)
        self.query.side_effect=OSError('injected layout failure')
        with self.assertRaisesRegex(OSError,'injected'):catalog_fds.collect_changes(self.root,524288,[])
        with self.assertRaises(OSError):os.fstat(self.opened[-1])


if __name__=='__main__':unittest.main()
