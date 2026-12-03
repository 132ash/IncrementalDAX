"""Portable source identity, malformed products, bounded ABI and delta lifetimes."""
import ctypes as C
import json
import os
from pathlib import Path
import shutil
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid
import random

ROOT=Path(__file__).resolve().parents[3]
sys.path[:0]=[str(ROOT/'linux/qemu'),str(ROOT/'benchmarks/support')]
from prepared_catalog import (HEADER, PreparedCatalog, PreparedRecords, compile_catalog,
                              source_identity, INDEX)
from compact_catalog import HEADER as BASE_HEADER, RECORD, EXTENT
from catalog_wire import payloads,decode_batch,HEADER as WIRE_HEADER,WINDOW,MAX_RECORDS,MAX_WIRE

CONFIG=dict(min_native_bytes=8192,descriptors='trained',source_policy='adaptive',
            dense_hint_bytes=65536,hint_cache='on')


class RuntimeBindings:
    def __init__(self):
        self.manager=type('Manager',(),{})();self.manager.bindings=[]
    def bind_ranges(self,source,fd,runs):
        for r in runs:
            self.manager.bindings.append(dict(index=len(self.manager.bindings)+7,generation=9,
                offset=(len(self.manager.bindings)+1)*(4<<20),length=r['length'],
                **{'file-offset':r['file_offset']},device=source['device'],inode=source['inode']))
    def coordinate(self,source,offset,length):
        for b in self.manager.bindings:
            if (b['device'],b['inode'])==(source['device'],source['inode']) and b['file-offset']<=offset and offset+length<=b['file-offset']+b['length']:
                return b['index'],b['generation'],b['offset']+offset-b['file-offset']


class PreparedTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.source=self.root/'source.data'
        header=bytearray(390);header[:24]=bytes.fromhex('4c534d5400010200657e63d29444084ca2d2c8ec4fcfae8a')
        struct.pack_into('<II3Q',header,24,390,3,0,0,8<<20)
        header[56:93]=str(uuid.uuid4()).encode()+b'\0'
        trailer=bytearray(header);struct.pack_into('<I3Q',trailer,28,6,(8<<20)-4096,0,8<<20)
        with self.source.open('wb') as f:
            f.truncate(8<<20);f.write(header);f.seek((8<<20)-4096);f.write(trailer)
        self.source.chmod(0o444);self.fd=os.open(self.source,os.O_RDONLY)
        st=os.fstat(self.fd);self.identity=dict(device=st.st_dev,inode=st.st_ino,bytes=st.st_size)
        self.runs=[dict(kind='immutable',source=0,logical=0,file_offset=4096,length=32768)]
        self.layouts=[dict(ino=5,generation=2,size=12288,extents=[dict(logical=0,physical=0,length=12288)],heat=[dict(logical=0,length=4096)]),
                      dict(ino=6,generation=3,size=4096,extents=[dict(logical=0,physical=16384,length=4096)]),
                      dict(ino=7,generation=4,size=8193,extents=[dict(logical=0,physical=20480,length=12288)])]
        self.backend=type('Backend',(),dict(directory=self.root))()
        self.path=self.root/'catalog.prepared'
        self.mock=patch('native_catalog.sources',side_effect=lambda *a:(dict(sources=[self.identity],runs=self.runs),[os.dup(self.fd)]))
        self.mock.start()
    def tearDown(self):
        self.mock.stop();os.close(self.fd);self.tmp.cleanup()
    def compile(self,**kw):
        return compile_catalog(self.path,self.backend,self.layouts,8<<20,[self.source],CONFIG,**kw)
    def open(self):return PreparedCatalog(self.path,CONFIG,8<<20)
    def mutate(self,change):
        data=self.path.read_bytes();magic,ver,flags,n,size=HEADER.unpack_from(data)
        meta=json.loads(data[HEADER.size:HEADER.size+n]);base=bytearray(data[HEADER.size+n:]);change(meta,base)
        encoded=json.dumps(meta,separators=(',',':')).encode()
        self.path.chmod(0o644);self.path.write_bytes(HEADER.pack(magic,ver,flags,len(encoded),len(base))+encoded+base);self.path.chmod(0o444)
    def test_portable_copy_and_bound_binary_match_legacy_fields(self):
        result=self.compile();self.assertTrue(result['verification']['fields_and_ranges_equal'])
        relocated=self.root/'moved.data';shutil.copy2(self.source,relocated)
        self.assertNotEqual(relocated.stat().st_ino,self.source.stat().st_ino)
        base=self.open()
        try:
            bindings=RuntimeBindings();coordinates,metrics=base.bind(bindings,[relocated])
            records=PreparedRecords(base,coordinates)
            for payload in payloads(base,coordinates):
                self.assertLessEqual(len(payload),MAX_WIRE)
                storage,buffer,rows,count=decode_batch(payload)
                for row in rows:
                    expected=records[row.ino];actual=[]
                    for n in range(row.count):
                        values=struct.unpack('<5Q',C.string_at(row.extents+n*40,40))
                        actual.append(dict(zip(('logical','offset','length','binding','generation'),values)))
                    self.assertEqual(actual,expected['extents'])
                    self.assertEqual((row.generation,row.size),(expected['generation'],expected['size']))
            self.assertEqual(records[6]['extents'],[])
            self.assertEqual(sum(e['length'] for e in records[7]['extents']),8192)
        finally:base.close()
    def test_wrong_source_generation_fails_before_binding_and_closes_fds(self):
        self.compile();base=self.open();other=self.root/'wrong.data';shutil.copy2(self.source,other)
        other.chmod(0o644)
        with other.open('r+b') as f:f.seek(56);f.write(str(uuid.uuid4()).encode())
        other.chmod(0o444);bindings=RuntimeBindings();before=len(os.listdir('/proc/self/fd'))
        try:
            with self.assertRaises(ValueError):base.bind(bindings,[other])
            self.assertEqual(bindings.manager.bindings,[])
            self.assertEqual(len(os.listdir('/proc/self/fd')),before)
        finally:base.close()
    def test_mutable_product_rejected_and_other_pending_file_preserved(self):
        self.compile();self.path.chmod(0o644)
        with self.assertRaisesRegex(ValueError,'immutable'):self.open()
        pending=self.path.with_suffix('.prepared.pending');pending.write_bytes(b'owned by another compiler')
        with self.assertRaises(FileExistsError):self.compile()
        self.assertEqual(pending.read_bytes(),b'owned by another compiler')
    def test_policy_image_version_and_truncation_rejected(self):
        self.compile()
        for config,image in [(dict(CONFIG,min_native_bytes=0),8<<20),(CONFIG,4<<20)]:
            with self.assertRaises(ValueError):PreparedCatalog(self.path,config,image)
        original=self.path.read_bytes()
        for data in [b'',original[:16],original[:-1],original+bytes(8),original[:8]+struct.pack('<I',2)+original[12:]]:
            self.path.chmod(0o644);self.path.write_bytes(data);self.path.chmod(0o444)
            with self.assertRaises((ValueError,struct.error)):self.open()
    def test_extent_overflow_alignment_file_source_and_epoch_rejected(self):
        self.compile();original=self.path.read_bytes()
        for field,value in [(0,1),(0,(1<<64)-4096),(1,(1<<64)-4096),(2,16384),(3,999),(4,2)]:
            self.path.chmod(0o644);self.path.write_bytes(original)
            self.mutate(lambda m,b:struct.pack_into('<Q',b,BASE_HEADER.size+RECORD.size+field*8,value))
            with self.assertRaises(ValueError):self.open()
    def test_record_index_and_batch_count_rejected(self):
        self.compile();original=self.path.read_bytes()
        mutations=[lambda m,b:m['batches'][0].__setitem__(2,8193),
                   lambda m,b:m.__setitem__('records',1<<63),
                   lambda m,b:struct.pack_into('<Q',b,BASE_HEADER.size+24,(1<<64)-1),
                   lambda m,b:struct.pack_into('<Q',b,BASE_HEADER.unpack_from(b)[2]+8,0)]
        for mutation in mutations:
            self.path.chmod(0o644);self.path.write_bytes(original);self.mutate(mutation)
            with self.assertRaises(ValueError):self.open()
    def test_empty_default_delta_and_clone_do_not_resurrect_old_ranges(self):
        self.compile(omit_empty=True);base=self.open()
        try:
            coords,_=base.bind(RuntimeBindings(),[self.source]);records=PreparedRecords(base,coords)
            self.assertNotIn(6,records)
            records[6]=dict(ino=6,generation=3,size=8192,extents=[dict(logical=0,offset=4<<20,length=8192,binding=7,generation=9)])
            child=records.clone()
            records[6]=dict(ino=6,generation=3,size=4096,extents=[])
            self.assertEqual(records[6]['extents'],[])
            self.assertEqual(len(child[6]['extents']),1)
            records[5]=dict(ino=5,generation=2,size=0,extents=[])
            records[5]=dict(ino=5,generation=8,size=12288,extents=[])
            self.assertEqual(records[5]['generation'],8);self.assertEqual(records[5]['extents'],[])
            self.assertIs(records.base,child.base)
        finally:base.close()

    def test_batched_identities_preserve_delta_generations_and_empty_files(self):
        self.compile();base=self.open()
        try:
            coords,_=base.bind(RuntimeBindings(),[self.source]);records=PreparedRecords(base,coords)
            originals=[records.identity(ino) for ino in (5,6,7)]
            rows=[dict(ino=r['ino'],generation=r['generation']) for r in originals]
            rows.extend([dict(ino=5,generation=8),dict(ino=999,generation=1)])
            child=records.clone()
            records[5]=dict(ino=5,generation=8,size=0,extents=[])
            records[999]=dict(ino=999,generation=1,size=4096,extents=[])
            repeated=(rows*2000)[:8193]
            for current in (child,records):
                expected=[value for r in repeated if (value:=current.identity(r['ino'])) is not None
                          and value['generation']==r['generation']]
                self.assertEqual(current.identities(repeated),expected)
                with patch('catalog_native.codec',return_value=None):
                    self.assertEqual(current.identities(repeated),expected)
        finally:base.close()
    def test_zero_cross_source_and_hardlink_identity(self):
        self.runs=[dict(kind='immutable',source=0,logical=0,file_offset=4096,length=512),
                   dict(kind='zero',logical=512,length=7680),
                   dict(kind='immutable',source=0,logical=8192,file_offset=12288,length=4096)]
        self.compile();base=self.open()
        try:
            coords,_=base.bind(RuntimeBindings(),[self.source]);records=PreparedRecords(base,coords)
            self.assertEqual([(e['logical'],e['length']) for e in records[5]['extents']],[(8192,4096)])
            hardlink=self.root/'alias.data';os.link(self.source,hardlink)
            fds=base.associate([hardlink])
            for fd in fds:os.close(fd)
        finally:base.close()
    def test_envelope_preserves_disjoint_shared_and_training_ranges(self):
        self.layouts.append(dict(ino=9,generation=5,size=12288,extents=[dict(logical=0,physical=4<<20,length=12288)],heat=[dict(logical=0,length=4096)]))
        self.runs.append(dict(kind='immutable',source=0,logical=4<<20,file_offset=(4<<20)+4096,length=12288))
        config=dict(CONFIG,binding_layout='envelope')
        result=compile_catalog(self.path,self.backend,self.layouts,8<<20,[self.source],config,omit_empty=True)
        self.assertEqual(result['windows'],1)
        self.assertTrue(result['verification']['fields_and_ranges_equal'])
        base=PreparedCatalog(self.path,config,8<<20)
        try:
            self.assertEqual(base.meta['windows'],[[0,0,6<<20]])
            self.assertEqual({r[2] for r in base.meta['sections']},{0,2})
            self.assertEqual({r[2] for r in base.meta['seed_sections']},{0,2})
            self.assertEqual(base.count,3)
        finally:base.close()
    def test_saved_base_and_delta_restore_independently(self):
        from native_catalog import NativeCatalog
        self.compile(omit_empty=True);base=self.open();bindings=RuntimeBindings()
        bindings.backend=None
        coordinates,_=base.bind(bindings,[self.source])
        catalog=NativeCatalog(bindings);catalog.records=PreparedRecords(base,coordinates)
        catalog.records[5]=dict(ino=5,generation=2,size=0,extents=[])
        path=self.root/'snapshot.json';catalog.save_prepared_state(path)
        restored=NativeCatalog.restore_prepared_state(bindings,path)
        try:
            self.assertEqual(restored.records[5],catalog.records[5])
            self.assertEqual(restored.records[7],catalog.records[7])
            self.assertNotIn(6,restored.records)
            state=json.loads(path.read_text());state['artifact_generation']=str(uuid.uuid4());path.write_text(json.dumps(state))
            with self.assertRaises(ValueError):NativeCatalog.restore_prepared_state(bindings,path)
        finally:restored.records.base.close();base.close()
    def test_wire_rejects_length_count_and_source_overflow(self):
        self.compile();base=self.open()
        try:
            coords,_=base.bind(RuntimeBindings(),[self.source]);payload=next(payloads(base,coords))
            bad=[payload[:-1],payload+bytes(1)]
            for at,value in [(8,3),(12,MAX_RECORDS+1),(16,1025),(20,1)]:
                row=bytearray(payload);struct.pack_into('<I',row,at,value);bad.append(bytes(row))
            row=bytearray(payload);struct.pack_into('<Q',row,WIRE_HEADER.size+16,(1<<64)-4096);bad.append(bytes(row))
            for value in bad:
                with self.assertRaises(ValueError):decode_batch(value)
        finally:base.close()

    def test_tail_source_is_explicit_and_wire_keeps_actual_size(self):
        configuration=dict(CONFIG,tail_read=True)
        compile_catalog(self.path,self.backend,self.layouts,8<<20,[self.source],configuration)
        base=PreparedCatalog(self.path,configuration,8<<20)
        try:
            coordinates,_=base.bind(RuntimeBindings(),[self.source])
            records=PreparedRecords(base,coordinates)
            self.assertEqual(records[7]['size'],8193)
            self.assertEqual(sum(e['length'] for e in records[7]['extents']),12288)
            payload=next(payloads(base,coordinates))
            self.assertEqual(WIRE_HEADER.unpack_from(payload)[1],2)
            for codec in (None,__import__('catalog_wire').codec()):
                with patch('catalog_wire.codec',return_value=codec):
                    storage,buffer,rows,count=decode_batch(payload)
                    self.assertEqual(next(row.size for row in rows if row.ino==7),8193)
                    old=bytearray(payload);struct.pack_into('<I',old,8,1)
                    with self.assertRaises(ValueError):decode_batch(bytes(old))
            # Coverage beyond the one physical tail page is always invalid.
            self.mutate(lambda m,b:struct.pack_into('<Q',b,
                BASE_HEADER.size+RECORD.size+EXTENT.size+RECORD.size+RECORD.size+16,16384))
            with self.assertRaises(ValueError):PreparedCatalog(self.path,configuration,8<<20)
        finally:base.close()

    def test_full_page_tail_scope_omits_subpage_file_and_preserves_eof(self):
        self.layouts.append(dict(ino=8,generation=1,size=511,
            extents=[dict(logical=0,physical=12288,length=4096)]))
        configuration=dict(CONFIG,min_native_bytes=0,tail_read=True,tail_full_page_files=True)
        result=compile_catalog(self.path,self.backend,self.layouts,8<<20,[self.source],
                               configuration,omit_empty=True)
        base=PreparedCatalog(self.path,configuration,8<<20)
        try:
            coordinates,_=base.bind(RuntimeBindings(),[self.source])
            records=PreparedRecords(base,coordinates)
            self.assertIsNone(records.get(8))
            self.assertEqual(records[6]['size'],4096)
            self.assertEqual(records[7]['size'],8193)
            self.assertEqual(sum(e['length'] for e in records[7]['extents']),12288)
            with self.assertRaises(ValueError):
                PreparedCatalog(self.path,dict(configuration,tail_full_page_files=False),8<<20)
        finally:base.close()

    def test_reused_base_keeps_historical_cut_and_child_deltas_independent(self):
        from native_catalog import NativeCatalog
        self.compile(omit_empty=True);base=self.open();bindings=RuntimeBindings();bindings.backend=None
        coordinates,_=base.bind(bindings,[self.source])
        parent=NativeCatalog(bindings);parent.records=PreparedRecords(base,coordinates)
        early=dict(ino=5,generation=2,size=0,extents=[])
        late=dict(ino=5,generation=8,size=4096,extents=[])
        parent.records[5]=early
        first=self.root/'early.json';parent.save_prepared_state(first)
        parent.records[5]=late
        second=self.root/'late.json';parent.save_prepared_state(second)
        try:
            with patch.object(PreparedCatalog,'validate',side_effect=AssertionError('base revalidated')):
                old=NativeCatalog.restore_prepared_state(bindings,first,base=base)
                new=NativeCatalog.restore_prepared_state(bindings,second,base=base)
                child1=old.fork(bindings);child2=old.fork(bindings)
            self.assertIs(old.records.base,base);self.assertIs(new.records.base,base)
            self.assertEqual(old.records[5],early);self.assertEqual(new.records[5],late)
            child1.records[5]=late
            self.assertEqual(child2.records[5],early);self.assertEqual(old.records[5],early)
            old.records.close()
            self.assertEqual(child2.records[7],parent.records[7])
            state=json.loads(first.read_text());state['delta'].append(state['delta'][0])
            first.write_text(json.dumps(state))
            with self.assertRaises(ValueError):NativeCatalog.restore_prepared_state(bindings,first,base=base)
            self.assertEqual(child2.records[5],early)
            self.assertIsNotNone(base.mapping)
        finally:base.close()

    def test_reuse_rejects_replaced_artifact_even_with_identical_bytes(self):
        self.compile();base=self.open()
        try:
            original=self.root/'original.prepared';self.path.rename(original)
            shutil.copy2(original,self.path)
            with self.assertRaisesRegex(ValueError,'identity changed'):
                base.verify_reuse(self.path,CONFIG,8<<20,base.meta['artifact_generation'])
            self.assertIsNotNone(base.mapping)
        finally:base.close()

    def test_native_codec_matches_python_on_valid_and_damaged_batches(self):
        import catalog_wire
        from catalog_native import codec
        library=codec()
        if library is None:self.skipTest('native codec not built')
        self.compile();base=self.open()
        try:
            coordinates,_=base.bind(RuntimeBindings(),[self.source])
            original=next(payloads(base,coordinates));rng=random.Random(1201)
            samples=[original]
            for _ in range(500):
                value=bytearray(original)
                for _ in range(rng.randrange(1,5)):
                    at=rng.randrange(len(value));value[at]=rng.randrange(256)
                samples.append(bytes(value))
            def outcome(payload,native):
                with patch.object(catalog_wire,'codec',return_value=native):
                    try:
                        storage,buffer,rows,total=decode_batch(payload)
                        return bytes(storage),[(r.ino,r.generation,r.size,r.count) for r in rows],total
                    except ValueError:return 'invalid'
            for payload in samples:
                self.assertEqual(outcome(payload,library),outcome(payload,None))
        finally:base.close()

if __name__=='__main__':unittest.main()
