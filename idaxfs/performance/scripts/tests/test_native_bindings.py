"""Immutable range authorization, reuse and failure behavior of batch binding."""
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0,str(ROOT/'linux/qemu'))
from bindings import BindingManager
from native import NativeBindings, handoff_mapping


class QMP:
    def __init__(self, source, fail=False):
        self.source, self.fail, self.calls = source, fail, []

    def execute(self, name, args=None, fd=None):
        self.calls.append((name,args))
        if name == 'x-idax-bind-ranges':
            if self.fail:
                raise RuntimeError('injected atomic batch rejection')
            return [dict(r,device=self.source['device'],inode=self.source['inode'],
                layer=self.source['inode'],refs=0,ready=True) for r in args['ranges']]


class NativeBindingTests(unittest.TestCase):
    def setUp(self):
        self.file = tempfile.TemporaryFile()
        self.file.truncate(32768)
        st = os.fstat(self.file.fileno())
        self.source = dict(device=st.st_dev,inode=st.st_ino)
        self.qmp = QMP(self.source)
        self.manager = BindingManager.__new__(BindingManager)
        self.manager.bindings, self.manager.generations = [], {}
        self.manager.capacity = 4<<30
        self.native = NativeBindings.__new__(NativeBindings)
        self.native.manager = self.manager
        self.native.guest = type('Guest',(),{'vm':type('VM',(),{'qmp':self.qmp})()})()

    def tearDown(self):
        self.file.close()

    def bind(self, *ranges):
        self.native.bind_ranges(self.source,self.file.fileno(),
            [dict(file_offset=start,length=size) for start,size in ranges])

    def test_union_authorizes_exact_bytes_and_keeps_gaps(self):
        self.bind((4096,4096),(8192,4096),(4096,4096),(20480,4096))
        ranges = self.qmp.calls[-1][1]['ranges']
        self.assertEqual([(r['file-offset'],r['length']) for r in ranges],[(4096,8192),(20480,4096)])
        self.assertEqual(len([c for c in self.qmp.calls if c[0]=='x-idax-bind-ranges']),1)
        self.assertIsNone(self.native.coordinate(self.source,12288,4096))

    def test_native_envelope_stays_inside_complete_source_pages(self):
        self.source['bytes']=(5<<20)+123
        self.bind((4096,2<<20),(3<<20,2<<20))
        records=self.manager.bindings
        self.assertEqual(len(records),1)
        self.assertEqual((records[0]['file-offset'],records[0]['length']),(0,5<<20))
        self.assertIsNotNone(self.native.coordinate(self.source,3<<20,2<<20))
        self.assertIsNone(self.native.coordinate(self.source,5<<20,4096))

    def test_file_gpa_congruence_and_nonoverlap(self):
        self.bind((4096,4096),(20480,4096))
        records=self.manager.bindings
        for record in records:
            self.assertEqual(record['offset'] % (2<<20), record['file-offset'] % (2<<20))
        self.assertLessEqual(records[0]['offset']+records[0]['length'], records[1]['offset'])

    def test_reuse_preserves_binding_and_generation(self):
        self.bind((4096,8192))
        identity = self.native.coordinate(self.source,8192,4096)
        self.qmp.calls.clear()
        self.bind((8192,4096))
        self.assertEqual(self.qmp.calls,[])
        self.assertEqual(self.native.coordinate(self.source,8192,4096),identity)
        self.assertEqual(len(self.manager.bindings),1)

    def test_rejected_batch_publishes_no_local_records(self):
        self.qmp.fail = True
        with self.assertRaisesRegex(RuntimeError,'batch rejection'):
            self.bind((0,4096),(8192,4096))
        self.assertEqual(self.manager.bindings,[])
        self.assertEqual(self.manager.generations,{})

    def test_equal_offset_different_inode_cannot_reuse(self):
        self.bind((4096,4096))
        other = dict(self.source,inode=self.source['inode']+1)
        self.assertIsNone(self.native.coordinate(other,4096,4096))


class HandoffBarrierTests(unittest.TestCase):
    def guest(self, fail=False):
        started, installed, completed = threading.Event(), threading.Event(), threading.Event()
        class QMP:
            def execute(self, name, args):
                started.set()
                if not installed.wait(2): raise RuntimeError('handoff did not overlap preparation')
                completed.set()
                if fail: raise RuntimeError('EPT preparation failed')
                return {'bytes':4096}
        class Guest:
            vm=type('VM',(),{'qmp':QMP()})()
            def call(self, name, **kwargs):
                if not started.wait(2): raise RuntimeError('preparation did not start')
                installed.set()
                return {'shared_pages':1}
        return Guest(),completed
    def test_preparation_and_install_overlap_and_join(self):
        guest,completed=self.guest()
        result=handoff_mapping(guest,[{}],[{}])
        self.assertTrue(completed.is_set())
        self.assertEqual(result['prepared']['bytes'],4096)
        self.assertEqual(result['files']['shared_pages'],1)
    def test_failed_preparation_does_not_publish_success(self):
        guest,completed=self.guest(fail=True)
        with self.assertRaisesRegex(RuntimeError,'EPT preparation failed'):
            handoff_mapping(guest,[{}],[{}])
        self.assertTrue(completed.is_set())


if __name__=='__main__':
    unittest.main()
