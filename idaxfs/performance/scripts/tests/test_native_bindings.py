"""Immutable range authorization, reuse and failure behavior of batch binding."""
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0,str(ROOT/'linux/qemu'))
from bindings import BindingManager
from native import NativeBindings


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


if __name__=='__main__':
    unittest.main()
