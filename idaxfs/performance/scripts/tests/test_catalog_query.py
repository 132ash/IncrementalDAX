"""Dynamic query bounds, exact residency and post-handoff heat."""
import ctypes as C
import errno
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[3]
sys.path[:0]=[str(ROOT/'performance/scripts'),str(ROOT/'benchmarks/support'),str(ROOT/'linux/qemu')]
import catalog_query as wire
from demand_catalog_guest import Batch,Extent
from native_catalog import NativeCatalog


class QueryTests(unittest.TestCase):
    def test_handoff_restores_window_policy_on_success_and_failure(self):
        for initial in (False,True):
            for failed in (False,True):
                with self.subTest(initial=initial,failed=failed):
                    state=dict(eager=initial);calls=[]
                    def execute(command,args):
                        self.assertEqual(command,'x-idax-window-policy')
                        previous=state.copy();state.update(args);calls.append(args['eager'])
                        return previous
                    guest=SimpleNamespace(lightweight_features=dict(handoff_lazy_windows=True),
                        vm=SimpleNamespace(qmp=SimpleNamespace(execute=execute)))
                    catalog=NativeCatalog.__new__(NativeCatalog)
                    catalog.bindings=SimpleNamespace(guest=guest)
                    def handoff():
                        self.assertFalse(state['eager'])
                        if failed:raise ValueError('handoff failed')
                        return dict(elapsed_ns=0,files=3)
                    with patch.object(catalog,'_handoff',side_effect=handoff):
                        if failed:
                            with self.assertRaisesRegex(ValueError,'handoff failed'):catalog.handoff()
                        else:
                            result=catalog.handoff()
                            self.assertEqual(result['files'],3)
                            self.assertGreater(result['elapsed_ns'],0)
                    self.assertEqual(calls,[False,initial])
                    self.assertEqual(state['eager'],initial)

    def test_native_helper_rejects_invalid_requests_before_opening_handles(self):
        wire.initialize_native()
        if wire.NATIVE is None:self.skipTest('native query helper is not built')
        for data in (b'',wire.HEADER.pack(b'IDAXIDS1',3,1)+b'\0'*24,
                     wire.HEADER.pack(b'IDAXIDS1',1,1025),
                     wire.HEADER.pack(b'IDAXIDS1',1,1)+wire.IDENTITY.pack(1,1<<32,4096)):
            with self.assertRaises(OSError) as error:wire.native_query(-1,-1,data)
            self.assertEqual(error.exception.errno,errno.EINVAL)
        with self.assertRaises(OSError):
            wire.native_query(-1,-1,wire.identities([dict(ino=1,generation=2,size=4096)],1))

    def test_identity_roundtrip_and_bounds(self):
        rows=[dict(ino=n+1,generation=2,size=12289) for n in range(wire.MAX_FILES)]
        self.assertEqual(wire.decode_identities(wire.identities(rows,1)),(1,rows))
        for bad in ([],rows+[rows[0]],[dict(rows[0],generation=1<<32)]):
            with self.assertRaises(ValueError):wire.identities(bad,1)
        data=wire.identities(rows,2)
        for bad in (data[:-1],data+b'\0',b'wrong'+data[5:]):
            with self.assertRaises(ValueError):wire.decode_identities(bad)

    def test_response_rejects_truncation_and_excess_before_decoding(self):
        data=wire.reply(b'xyz',dict(query_ns=2))
        body,metrics=wire.decode_reply(data)
        self.assertEqual(bytes(body),b'xyz');self.assertEqual(metrics,dict(query_ns=2))
        for bad in (data[:-1],data+b'\0',wire.HEADER.pack(b'IDAXQRY1',0,wire.MAX_DATA+1)):
            with self.assertRaises(ValueError):wire.decode_reply(bad)
        with self.assertRaises(ValueError):wire.files(wire.FILE.pack(1,2,4096,2)+b'\0'*40)

    def test_packed_query_preserves_every_cursor_range(self):
        source=[dict(logical=n*8192,offset=n*4096,length=4096,binding=1,generation=3) for n in range(9000)]
        capacities=[]
        def ioctl(fd,op,request,mutate):
            capacities.append(request.count);start=request.installed;rows=source[start:start+request.count]
            values=C.cast(request.extents,C.POINTER(Extent))
            for n,row in enumerate(rows):values[n]=Extent(**row)
            request.installed=start+len(rows);request.count=len(rows)
        batch=Batch.__new__(Batch);batch.control=1
        with patch('demand_catalog_guest.fcntl.ioctl',side_effect=ioctl):
            self.assertEqual(wire.extents(batch.ranges(2,2,packed=True)),source)
        self.assertEqual(capacities[:4],[64,256,1024,4096])
        self.assertLessEqual(max(capacities),8192)

    def test_resident_intersection_keeps_holes_and_tail_private(self):
        source=[dict(logical=n,length=4096,offset=65536+n,binding=1,generation=2) for n in (0,8192)]
        resident=[dict(logical=0,length=16384)]
        self.assertEqual(wire.intersect(source,resident,12289),source)
        with self.assertRaises(ValueError):wire.intersect(source,[dict(logical=4096,length=1)],12289)

    def test_packed_residency_omits_only_the_incomplete_tail_page(self):
        def ioctl(fd,op,request,mutate):
            values=C.cast(request.extents,C.POINTER(Extent))
            values[0]=Extent(logical=4096,offset=0,length=12288,binding=(1<<64)-1,generation=0)
            request.count=1;request.installed=4
        batch=Batch.__new__(Batch);batch.control=1
        with patch('demand_catalog_guest.fcntl.ioctl',side_effect=ioctl):
            self.assertEqual(wire.extents(batch.ranges(2,1,packed=True,limit=12288)),[
                dict(logical=4096,offset=0,length=8192,binding=(1<<64)-1,generation=0)])
            self.assertEqual(batch.ranges(2,1,packed=True,limit=4096),b'')

    def test_handoff_only_materializes_resident_records_and_hot_is_queried_again(self):
        source=dict(ino=1,generation=2,size=12289,extents=[
            dict(logical=0,offset=65536,length=4096,binding=1,generation=7),
            dict(logical=8192,offset=73728,length=4096,binding=1,generation=7)])
        class Guest:
            handed=[];hot_calls=0
            def call(self,op,**kw):
                if op=='catalog-accessed-packed':return wire.reply(wire.CHANGE.pack(1,2,0,0)+wire.CHANGE.pack(2,2,0,0),{})
                if op=='catalog-handoff':
                    self.handed.extend(kw['files']);return dict(rows=[dict(installed=2)],elapsed_ns=1)
                raise AssertionError(op)
            def call_binary(self,op,payload):
                mode,rows=wire.decode_identities(payload)
                if mode==1:
                    return wire.reply(wire.FILE.pack(1,2,12289,1)+wire.EXTENT.pack(0,0,16384,(1<<64)-1,0),dict(elapsed_ns=1))
                self.hot_calls+=1
                return wire.reply(wire.EXTENT.pack(8192,73728,4096,1,7),dict(elapsed_ns=1))
        guest=Guest();bindings=type('Bindings',(),dict(guest=guest,backend=None))()
        catalog=NativeCatalog(bindings);catalog.records[1]=source
        catalog.records[2]=dict(ino=2,generation=2,size=4096,extents=[])
        with catalog.frozen(),patch('native_memory.prefault',return_value={}):
            with patch.object(catalog.records,'get',wraps=catalog.records.get) as lookup:
                catalog.handoff()
                self.assertEqual([c.args[0] for c in lookup.call_args_list],[1])
            hot=catalog.hot()
        self.assertEqual(guest.handed,[source])
        self.assertEqual(hot,[dict(logical=8192,offset=73728,length=4096,binding=1,generation=7)])
        self.assertEqual(guest.hot_calls,1)
        catalog.records.close()


if __name__=='__main__':unittest.main()
