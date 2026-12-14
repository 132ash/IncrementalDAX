"""Publication failures and asynchronous capture barriers, without KVM."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import broker
from observe import backing_files


class CaptureTests(unittest.TestCase):
    def test_static_capture_flushes_without_sealing_or_handoff_and_forks_private_upper(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);b=broker.Broker.__new__(broker.Broker)
            b.work=root;b.device=root/'device';b.config=dict(size=4096)
            b.bindings=[];b.binding_generations={};b.native_dir=root/'native';b.native_dir.mkdir()
            for name in ('data','index'):(b.native_dir/name).write_bytes(name.encode())
            (b.native_dir/'image.json').write_text(json.dumps(dict(upper={k:str(b.native_dir/k) for k in ('data','index')})))
            b.last_root=root/'root.json';b.last_root.write_text('{"sources":[],"nodes":[],"generation":1}')
            b.connect=lambda:None;b.fault=lambda _:None;b.root=lambda:{}
            b.retire_bindings=lambda:dict(retired_bindings_released=0,pinned_retired_bindings=[])
            calls=[]
            def native(op):calls.append(op);return {},[]
            b.call_native=native
            class Guest:
                def call(self,op,**_):calls.append(op);return {}
            b.guest=Guest()
            with patch.dict(os.environ,IDAX_INCREMENTAL_SEAL='off',IDAX_CAPTURE_HANDOFF='on',IDAX_FORK_TIMELINE=''),patch.object(broker,'command',return_value={}):
                value=b.capture(root/'capture')
            self.assertIn('flush',calls);self.assertNotIn('checkpoint',calls);self.assertNotIn('handoff',calls)
            self.assertFalse(value['handoff_enabled']);self.assertFalse(value['incremental_seal'])
            saved=json.loads(Path(value['metadata']).read_text())
            (b.native_dir/'data').write_bytes(b'parent changed')
            self.assertEqual(Path(saved['private_upper']['data']).read_bytes(),b'data')
            child=root/'child';child.mkdir()
            copied=broker.copy_private_upper(saved['private_upper'],child)
            self.assertNotEqual(Path(copied['data']).stat().st_ino,Path(saved['private_upper']['data']).stat().st_ino)

    def test_observer_distinguishes_stale_restore_input_from_live_root(self):
        with tempfile.TemporaryDirectory() as temp:
            work=Path(temp);native=work/'native';native.mkdir()
            restored=work/'idax-restored';restored.mkdir()
            body=native/'live.data';body.write_bytes(b'x'*4096)
            current=native/'root.json';old=restored/'root.json'
            current.write_text(json.dumps(dict(sources=[dict(path=str(body))],nodes=[])))
            old.write_text(json.dumps(dict(sources=[dict(path=str(restored/'deleted-source'))],nodes=[])))
            for directory,root in ((native,current),(restored,old)):
                (directory/'image.json').write_text(json.dumps(dict(nativeIndex=str(root),lowers=[],upper={})))
            files=backing_files([restored/'image.json',native/'image.json'])
            self.assertEqual({p for p,kind in files.values() if kind=='body'},{body})
            body.unlink()
            with self.assertRaises(FileNotFoundError):backing_files([native/'image.json'])

    def test_read_only_thaw_status_reconnect_does_not_retry_mutation(self):
        for fail_mutation in (False,True):
            with self.subTest(fail_mutation=fail_mutation),tempfile.TemporaryDirectory() as temp:
                b=broker.Broker.__new__(broker.Broker);b.guest=None;b.tx='capture';b.saved=None;b.bindings=[]
                b.last_root=Path(temp)/'root.json';b.last_root.write_text('{"generation":7}')
                b.retire_bindings=lambda:dict(retired_bindings_released=0,pinned_retired_bindings=[])
                events=[];connections=[]
                class Guest:
                    def __init__(self,first):self.first=first
                    def close(self):events.append('close')
                    def call(self,op,**args):
                        events.append(op)
                        if op=='status' and self.first:raise EOFError('queued reset')
                        if op=='restore-transaction' and fail_mutation:raise EOFError('lost mutation response')
                        return dict(frozen=True)
                def connect(**_):
                    b.guest=Guest(not connections);connections.append(b.guest)
                b.connect=connect
                if fail_mutation:
                    with self.assertRaises(EOFError):b.thaw()
                    self.assertNotIn('thaw',events)
                else:
                    self.assertTrue(b.thaw()['ready']);self.assertEqual(events.count('thaw'),1)
                self.assertEqual(len(connections),2)
                self.assertEqual(events.count('restore-transaction'),1)

    def test_retirement_requires_absent_inode_and_zero_refs(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);b=broker.Broker.__new__(broker.Broker)
            b.device=root/'device';b.last_root=root/'root.json';b.bindings=[]
            for n in range(3):
                path=root/f'body-{n}';path.write_bytes(bytes([n])*4096)
                st=path.stat();b.bindings.append(dict(index=n,generation=3,device=st.st_dev,inode=st.st_ino,
                    path=str(path),file_size=4096,refs=0))
            b.last_root.write_text(json.dumps(dict(sources=[dict(path=str(root/'body-0'))],nodes=[])))
            states=[dict(v,refs=1 if v['index']==2 else 0) for v in b.bindings];released=[]
            def command(_,request):
                if request['op']=='query':return dict(bindings=states)
                released.append((request['index'],request['generation']));return {}
            with patch.dict(os.environ,IDAX_RETIRED_BINDINGS='on'),patch.object(broker,'command',side_effect=command):
                result=b.retire_bindings()
            self.assertEqual(released,[(1,3)])
            self.assertEqual([r['index'] for r in b.bindings],[0,2])
            self.assertEqual(result['pinned_retired_bindings'][0]['refs'],1)

    def test_recycled_binding_slot_advances_generation_and_reuses_hole(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);b=broker.Broker.__new__(broker.Broker);b.device=root/'device'
            b.binding_generations={0:4,1:2};b.bindings=[dict(index=1,generation=2,offset=8192,length=4096,
                device=0,inode=0,file_size=4096)]
            path=root/'source';path.write_bytes(b'x'*4096);path.chmod(0o444)
            requests=[]
            def command(_,request,fd):requests.append(request);return dict(request)
            with path.open('rb') as stream,patch.object(broker,'command',side_effect=command):b.bind(stream.fileno(),path)
            self.assertEqual((requests[0]['index'],requests[0]['generation'],requests[0]['offset']),(0,5,0))

    def test_publish_order_and_failure(self):
        for mode in ('on','off'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temp:
                root=Path(temp);entries=[(root/n,dict(name=n)) for n in ('root.json','image.json','idax.json')]
                real_sync=os.fsync;calls=[]
                def sync(fd):
                    calls.append(os.readlink(f'/proc/self/fd/{fd}'));real_sync(fd)
                with patch.dict(os.environ,IDAX_BUNDLE_BATCH_SYNC=mode),patch.object(os,'fsync',side_effect=sync):
                    broker.publish_json(entries)
                self.assertEqual(len(calls),4 if mode=='on' else 6)
                for path,value in entries:self.assertEqual(json.loads(path.read_text()),value)
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);entries=[(root/n,{}) for n in ('root.json','image.json','idax.json')]
            with patch.dict(os.environ,IDAX_BUNDLE_BATCH_SYNC='on'),patch.object(os,'fsync',side_effect=OSError('disk failed')):
                with self.assertRaises(OSError):broker.publish_json(entries)
            self.assertEqual(list(root.iterdir()),[])

    def test_prepare_error_joins_before_eager_and_prevents_publication(self):
        for guest_error in (False,True):
            with self.subTest(guest_error=guest_error),tempfile.TemporaryDirectory() as temp:
                root=Path(temp);b=broker.Broker.__new__(broker.Broker)
                b.work=root;b.device=root/'device';b.config=dict(size=4096);b.bindings=[]
                b.last_root=root/'root.json';b.last_root.write_text('{"sources":[],"nodes":[]}')
                b.connect=lambda:None;b.fault=lambda _:None;b.root=lambda:{}
                b.call_native=lambda _:({},[])
                started=threading.Event();done=threading.Event();events=[]
                class Guest:
                    def call(self,op,**_):
                        if op=='ranges':return dict(rows=[dict(ino=1,generation=1,size=4096,
                            extent=dict(binding=0,generation=1,offset=0,length=4096))],
                            ino=2**64-1,page=0,epoch=1)
                        if op=='handoff':
                            if not started.wait(5):raise AssertionError('preparation not concurrent')
                            done.set()
                            if guest_error:raise RuntimeError('guest failed')
                            return dict(installed=1)
                        return {}
                b.guest=Guest()
                def command(_,request):
                    if request['op']=='prepare-source-batch':
                        started.set()
                        if not done.wait(5):raise AssertionError('guest did not overlap preparation')
                        events.append('prepared');raise RuntimeError('source failed')
                    if request['op']=='eager' and request['enabled']:
                        self.assertEqual(events,['prepared']);events.append('eager')
                    return {}
                with patch.dict(os.environ,IDAX_HANDOFF_BATCH='on',IDAX_CAPTURE_HANDOFF='on',IDAX_FORK_TIMELINE=''),patch.object(broker,'command',side_effect=command):
                    with self.assertRaises(RuntimeError):b.capture(root/'capture')
                self.assertEqual(events,['prepared','eager'])
                self.assertFalse((root/'capture/idax/idax.json').exists())


if __name__=='__main__':unittest.main()
