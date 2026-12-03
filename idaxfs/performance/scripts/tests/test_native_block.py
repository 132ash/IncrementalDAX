"""Root association, branch state and bounded reachability collection."""
import fcntl
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'linux/qemu'))
from native_block import BlockCatalog
from native_catalog import NativeCatalog
from native_block_gc import BlockGC


class BlockTests(unittest.TestCase):
    def test_association_pages_both_tables_and_keeps_snapshot_root(self):
        calls=[]
        class Bindings:
            backend=None
            manager=type('Manager',(),{'_refresh':lambda self:None})()
            def __init__(self):self.guest=self
            def call(self,operation,**value):calls.append((operation,value));return {}
            def bind_ranges(self,*args):pass
            def coordinate(self,*args):return 2,7,0
        bindings=Bindings();catalog=BlockCatalog(bindings)
        root=dict(generation=3,version=1,level=2,entry=0,image_bytes=4096,sources=[],nodes=[])
        with tempfile.TemporaryFile() as file,tempfile.TemporaryDirectory() as directory:
            file.truncate(8192)
            requested=[]
            def query(backend,**request):
                requested.append(request)
                first=len(requested)==1
                return dict(root=root,path='/root3',sources=[dict(kind='node',slot=0,bytes=8192)] if first else [],
                    mutable_count=2,mutable=[dict(logical=0 if first else 512,length=512)],
                    cursor=1,mutable_cursor=len(requested),complete=True,mutable_complete=not first), [os.dup(file.fileno())] if first else []
            with patch('native_block.source_request',side_effect=query):
                result=catalog.associate(initial=True)
            self.assertEqual(result['files'],0)
            self.assertEqual(result['batches'],2)
            self.assertEqual(requested[1]['generation'],3)
            self.assertEqual([v['action'] for op,v in calls if op=='catalog-block-root'],
                ['begin','sources','mutable','mutable','commit'])
            path=Path(directory)/'catalog.json';catalog.save_prepared_state(path)
            catalog.block_state=dict(root=dict(root,generation=4),minimum=0,path='/root4')
            restored=NativeCatalog.restore_prepared_state(bindings,path)
            self.assertEqual(restored.block_state['root']['generation'],3)
            self.assertEqual(restored.fork(bindings).block_state['root']['generation'],3)

    def test_failed_transfer_aborts_without_switching_visible_state(self):
        class Bindings:
            backend=None
            manager=type('Manager',(),{'_refresh':lambda self:None})()
            def __init__(self):self.guest=self;self.actions=[]
            def call(self,op,**value):self.actions.append(value.get('action'));return {}
        bindings=Bindings();catalog=BlockCatalog(bindings)
        original={'generation':1};catalog.block_state=original
        with patch('native_block.source_request',side_effect=OSError('transfer')):
            with self.assertRaises(OSError):catalog.associate()
        self.assertIs(catalog.block_state,original)
        self.assertEqual(bindings.actions,['abort'])

    def test_clean_checkpoint_keeps_lookup_root_and_failed_publication_retries(self):
        class Bindings:
            backend=None
            manager=type('Manager',(),{'_refresh':lambda self:None,'bindings':[]})()
            def __init__(self):self.guest=self;self.actions=[]
            def call(self,op,**value):
                self.actions.append(op);return dict(dirty=False)
        bindings=Bindings();catalog=BlockCatalog(bindings)
        state=dict(root=dict(generation=7),path='/root7',bindings=[],mutable_count=0)
        catalog.block_state=state
        with patch('native_block.source_request',side_effect=OSError('publication')) as query:
            result=catalog.checkpoint_update()
            self.assertTrue(result['retained_clean_root']);query.assert_not_called()
            self.assertIs(catalog.block_state,state)
            catalog.root_uncertain=True
            with self.assertRaises(OSError):catalog.checkpoint_update()
            query.assert_called_once()
        self.assertFalse(catalog.all_bindings_referenced())

    def test_gc_caches_retained_cuts_and_keeps_guest_root_after_disk_advance(self):
        with tempfile.TemporaryDirectory() as directory:
            d=Path(directory);pool=BlockGC()
            old=d/'old.data';old.write_bytes(b'a')
            new=d/'new.data';new.write_bytes(b'b')
            early=d/'early.json';latest=d/'latest.json'
            for root,body in ((early,old),(latest,new)):
                root.write_text(json.dumps(dict(sources=[dict(path=str(body))],nodes=[])))
            config=d/'image.json';snapshot=d/'snapshot.json'
            config.write_text(json.dumps(dict(nativeIndex=str(latest),upper={})))
            snapshot.write_text(json.dumps(dict(nativeIndex=str(early),upper={})))
            pool.register(config);pool.retained.add(snapshot)
            pool.retain_guest(config,early)
            for path in (old,new,early,latest):pool._own(path)
            pool.collect()
            with patch.object(Path,'read_text',side_effect=AssertionError('immutable root reread')):
                self.assertEqual(pool.collect()['removed'],[])
            pool.release(snapshot);pool.collect()
            self.assertTrue(old.exists());self.assertTrue(early.exists())
            pool.retain_guest(config,latest);pool.collect()
            self.assertFalse(old.exists());self.assertFalse(early.exists())
            self.assertTrue(new.exists());self.assertTrue(latest.exists())

    def test_gc_retained_child_and_open_binding_then_bounded_release(self):
        with tempfile.TemporaryDirectory() as directory:
            d=Path(directory);pool=BlockGC()
            old=d/'old.data';old.write_bytes(b'old')
            new=d/'new.data';new.write_bytes(b'new')
            def root(name,body):
                path=d/name;path.write_text(json.dumps(dict(sources=[dict(path=str(body))],nodes=[])));return path
            early=root('early.json',old);latest=root('latest.json',new)
            config=d/'image.json';snapshot=d/'snapshot.json';child=d/'child.json'
            def config_write(path,index):path.write_text(json.dumps(dict(nativeIndex=str(index),upper={})))
            config_write(config,latest);config_write(snapshot,early);config_write(child,early)
            pool.register(config);pool.register(child);pool.retained.add(snapshot)
            pool._own(old);pool._own(early);pool._own(new);pool._own(latest)
            self.assertEqual(pool.collect()['removed'],[])
            pool.release(snapshot)
            self.assertTrue(old.exists())
            pool.close(child)
            with old.open('rb') as held:
                fcntl.flock(held,fcntl.LOCK_SH)
                first=pool.collect(1)
                self.assertEqual(first['examined'],1)
                self.assertEqual(first['busy'],1)
                self.assertTrue(old.exists())
            for _ in range(8):last=pool.collect(1)
            self.assertFalse(old.exists());self.assertFalse(early.exists())
            self.assertTrue(new.exists());self.assertTrue(latest.exists())
            self.assertEqual(last['pending'],0)

    def test_gc_refuses_replaced_candidate(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'owned';path.write_bytes(b'a')
            pool=BlockGC();pool._own(path)
            replacement=path.with_name('replacement');replacement.write_bytes(b'b');replacement.replace(path)
            with self.assertRaises(ValueError):pool.collect()
            self.assertEqual(path.read_bytes(),b'b')


if __name__=='__main__':unittest.main()
