"""Visible snapshot pages and incremental registration after overlay changes."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'linux/qemu'))
from native_catalog import NativeCatalog

class Bindings:
    def __init__(self):
        self.backend=None
        self.manager=type('Manager',(),{'bindings':[]})()
        self.guest=self
        self.published=[]
    def bind_ranges(self,source,fd,rows):
        index=source['inode']
        if not any(b['index']==index for b in self.manager.bindings):
            self.manager.bindings.append(dict(index=index,generation=1,offset=index*(8<<20),length=8<<20))
    def coordinate(self,source,offset,length):
        return source['inode'],1,source['inode']*(8<<20)+offset
    def call(self,command,**request):
        self.published=request['files']
        return dict(files=len(self.published))

class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.file=tempfile.TemporaryFile()
        self.file.truncate(8<<20)
        self.bindings=Bindings()
        self.catalog=NativeCatalog(self.bindings)
        self.runs=[]
        self.sources=[dict(device=1,inode=n+1) for n in range(3)]
        self.mock=patch('native_catalog.sources',side_effect=self.query)
        self.mock.start()
    def tearDown(self):
        self.mock.stop();self.file.close()
    def query(self,*args):
        return dict(runs=self.runs,sources=self.sources),[os.dup(self.file.fileno()) for _ in self.sources]
    def layout(self,ino=5,size=12288,generation=2):
        return dict(ino=ino,generation=generation,size=size,extents=[dict(logical=0,physical=0,length=size)])

    def test_a_b_c_merged_snapshot_preserves_all_three_sources(self):
        self.runs=[dict(kind='immutable',source=n,logical=n*4096,file_offset=(n+2)*4096,length=4096) for n in range(3)]
        self.catalog.publish([self.layout()],12288)
        ext=self.catalog.records[5]['extents']
        self.assertEqual([(e['logical'],e['binding'],e['length']) for e in ext],[(0,1,4096),(4096,2,4096),(8192,3,4096)])
    def test_cross_source_page_and_zero_do_not_become_shared_entries(self):
        self.runs=[dict(kind='immutable',source=0,logical=0,file_offset=0,length=512),
            dict(kind='immutable',source=1,logical=512,file_offset=512,length=3584),
            dict(kind='zero',logical=4096,length=4096),
            dict(kind='immutable',source=2,logical=8192,file_offset=8192,length=4096)]
        self.catalog.publish([self.layout()],12288)
        self.assertEqual([(e['logical'],e['length']) for e in self.catalog.records[5]['extents']],[(8192,4096)])
    def test_replaced_and_deleted_files_drop_old_registration_coverage(self):
        self.runs=[dict(kind='immutable',source=0,logical=0,file_offset=0,length=12288)]
        self.catalog.publish([self.layout()],12288)
        self.runs=[dict(kind='immutable',source=1,logical=0,file_offset=0,length=4096)]
        self.catalog.publish([self.layout(size=4096,generation=3)])
        self.assertEqual({e['binding'] for e in self.bindings.published[0]['extents']},{2})
        self.catalog.publish([dict(ino=5,generation=3,size=0,extents=[])])
        self.assertEqual(self.bindings.published[0]['extents'],[])
        self.assertEqual(self.catalog.sections,{})
    def test_shared_subsection_is_retained_until_last_file_leaves(self):
        self.runs=[dict(kind='immutable',source=0,logical=0,file_offset=0,length=12288)]
        self.catalog.publish([self.layout(5),self.layout(6)],12288)
        self.catalog.publish([dict(ino=5,generation=2,size=0,extents=[])])
        self.assertEqual(len(self.catalog.sections),1)
        self.assertEqual(next(iter(self.catalog.sections.values())),1)

    def test_small_file_stays_private_until_it_grows(self):
        self.catalog.min_native_bytes=8192
        self.runs=[dict(kind='immutable',source=0,logical=0,file_offset=0,length=12288)]
        self.catalog.publish([self.layout(size=4096)],12288)
        self.assertEqual(self.bindings.manager.bindings,[])
        self.assertEqual(self.catalog.records[5]['extents'],[])
        self.catalog.publish([self.layout(size=12288,generation=3)])
        self.assertEqual(sum(e['length'] for e in self.catalog.records[5]['extents']),12288)

    def test_truncating_below_small_file_limit_retires_catalog_coverage(self):
        self.catalog.min_native_bytes=8192
        self.runs=[dict(kind='immutable',source=0,logical=0,file_offset=0,length=12288)]
        self.catalog.publish([self.layout()],12288)
        self.catalog.publish([self.layout(size=4096,generation=3)])
        self.assertEqual(self.catalog.records[5]['size'],4096)
        self.assertEqual(self.catalog.records[5]['extents'],[])
        self.assertEqual(self.catalog.sections,{})

    def test_trained_small_file_remains_shared_across_fork(self):
        self.catalog.min_native_bytes=65536
        self.runs=[dict(kind='immutable',source=0,logical=0,file_offset=0,length=12288)]
        row=dict(self.layout(),heat=[dict(logical=0,length=8192)])
        self.catalog.publish([row],12288)
        self.assertEqual(sum(e['length'] for e in self.catalog.records[5]['extents']),12288)
        child=self.catalog.fork(self.bindings)
        self.assertTrue(child.should_share(self.layout(size=4096)))
        self.assertFalse(child.should_share(self.layout(size=4096,generation=3)))

    def test_empty_change_set_does_not_republish_or_change_records(self):
        self.runs=[dict(kind='immutable',source=0,logical=0,file_offset=0,length=12288)]
        self.catalog.publish([self.layout()],12288)
        before=self.catalog.records[5]
        with patch.object(self.bindings,'call') as rpc:
            result=self.catalog.publish([])
        rpc.assert_not_called()
        self.assertEqual(result['batches'],0)
        self.assertEqual(self.catalog.records[5],before)

    def test_retry_after_publication_failure_preserves_section_references(self):
        self.runs=[dict(kind='immutable',source=0,logical=0,file_offset=0,length=12288)]
        self.catalog.publish([self.layout()],12288)
        self.runs=[dict(kind='immutable',source=1,logical=0,file_offset=0,length=12288)]
        with patch.object(self.bindings,'call',side_effect=OSError('injected publication failure')):
            with self.assertRaises(OSError):self.catalog.publish([self.layout()])
        self.catalog.publish([self.layout()])
        self.assertEqual(self.bindings.published[0]['ino'],0)
        self.assertEqual(self.catalog.sections,{(2,1,8):1})
        self.assertEqual({e['binding'] for e in self.catalog.records[5]['extents']},{2})

    def test_lost_acknowledgement_retries_seed_when_dirty_set_is_empty(self):
        self.runs=[dict(kind='immutable',source=0,logical=0,file_offset=0,length=12288)]
        with patch.object(self.bindings,'call',side_effect=OSError('lost acknowledgement')):
            with self.assertRaises(OSError):self.catalog.publish([self.layout()],12288)
        value=self.catalog.publish([])
        self.assertEqual(value['batches'],1)
        self.assertEqual(self.bindings.published[0]['ino'],0)
        self.assertFalse(self.catalog.seed_dirty)
