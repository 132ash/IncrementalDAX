#!/usr/bin/env python3
"""Exercise real Unix sockets: stale status, FD cleanup, and thaw ordering."""
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
from broker import Broker
from control import Guest


class Peer:
    def __init__(self,path,reject_root=False):
        self.listener=socket.socket(socket.AF_UNIX)
        self.listener.bind(str(path));self.listener.listen(8)
        self.listener.settimeout(.1)
        self.reject_root=reject_root;self.requests=[];self.errors=[];self.done=threading.Event()
        self.accepted=0;self.revalidated=False
        self.thread=threading.Thread(target=self.serve,daemon=True);self.thread.start()

    def serve(self):
        while not self.done.is_set():
            try:stream,_=self.listener.accept()
            except socket.timeout:continue
            except OSError:return
            self.accepted+=1
            try:
                with stream,stream.makefile('rb') as reader:
                    stream.settimeout(2)
                    assert reader.readline()==b'CONNECT 10555\n'
                    stream.sendall(b'OK 10555\n')
                    while line:=reader.readline():
                        request=json.loads(line);self.requests.append(request)
                        # Model a post-reset connection that acknowledges the
                        # transport but never answers its first status call.
                        if self.accepted==1:continue
                        op=request['op']
                        if op=='status':reply=dict(frozen=True,tx='sealed-tx',root_generation=7)
                        elif op=='restore-transaction':
                            assert request['tx']=='sealed-tx' and request['root_generation']==7
                            self.revalidated=not self.reject_root
                            reply={'error':'root mismatch'} if self.reject_root else {'ok':True}
                        elif op=='thaw':
                            assert self.revalidated and request['tx']=='sealed-tx' and request['consistent']
                            reply={'ok':True}
                        else:raise AssertionError(op)
                        stream.sendall((json.dumps(reply)+'\n').encode())
            except (BrokenPipeError,ConnectionResetError):pass
            except Exception as error:self.errors.append(error)

    def close(self):
        self.done.set();self.listener.close();self.thread.join(3)
        assert not self.thread.is_alive()


class ReconnectTests(unittest.TestCase):
    def run_case(self,reject_root):
        with tempfile.TemporaryDirectory() as temp:
            work=Path(temp);root=work/'root.json'
            root.write_text(json.dumps(dict(generation=7, sources=[], nodes=[])))
            peer=Peer(work/'vsock',reject_root)
            broker=Broker.__new__(Broker)
            broker.work=work;broker.vsock=work/'vsock';broker.guest=None
            broker.bindings=[]
            broker.tx=None;broker.saved={'tx':'sealed-tx'};broker.last_root=root
            try:
                with patch.dict(os.environ,IDAX_VSOCK_RECONNECT='fast'):
                    if reject_root:
                        with self.assertRaisesRegex(RuntimeError,'root mismatch'):broker.thaw()
                    else:
                        result=broker.thaw()
                        self.assertTrue(result['ready'])
                        self.assertEqual(result['live_bindings'],[])
                        self.assertEqual(result['retired_bindings_released'],0)
                        self.assertEqual(result['pinned_retired_bindings'],[])
                self.assertGreaterEqual(peer.accepted,2)
                ops=[r['op'] for r in peer.requests]
                self.assertIn('restore-transaction',ops)
                if reject_root:self.assertNotIn('thaw',ops)
                else:self.assertLess(ops.index('restore-transaction'),ops.index('thaw'))
            finally:
                if broker.guest:broker.guest.close()
                peer.close()
            self.assertEqual(peer.errors,[])

    def test_stale_status_reconnects_then_revalidates_before_thaw(self):
        self.run_case(False)

    def test_revalidation_failure_never_thaws(self):
        self.run_case(True)

    def test_failed_handshakes_release_descriptors(self):
        with tempfile.TemporaryDirectory() as temp:
            before=len(list(Path('/proc/self/fd').iterdir()))
            for _ in range(32):
                with self.assertRaises(OSError):Guest(Path(temp)/'absent',connect_timeout=.01)
            self.assertEqual(len(list(Path('/proc/self/fd').iterdir())),before)

    def test_timeout_never_issues_transaction_or_thaw(self):
        broker=Broker.__new__(Broker);broker.work=Path('/unused');broker.vsock=Path('/unused/vsock')
        broker.guest=None
        with patch.dict(os.environ,IDAX_VSOCK_RECONNECT='fast'), \
             patch('broker.Guest',side_effect=TimeoutError('stalled transport')) as guest, \
             patch('broker.time.monotonic',side_effect=[0,0,31]):
            with self.assertRaises(TimeoutError):broker.connect(reconnect=True)
        self.assertEqual(guest.call_count,1)
        self.assertIsNone(broker.guest)


if __name__=='__main__':unittest.main()
