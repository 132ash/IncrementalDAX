import json
import ctypes
import errno
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from host_file_pfn_query import (decode_rows,resident_vector,resident_spans,row_pfns,
                                 FOLIO,EXCEPTION,INVALID,MASK,MAX_CHUNK_PAGES,file_identity)
from host_file_pfn_query import PfnBatchEntries
from host_backing_pfn_batch import PfnProbePool,parallel_calibration,shared_vmm_bytes


def scalar_decode(rows):
    counts={};pfns=set()
    for _,bit,found,code in (map(int,row) for row in rows):
        if bit not in (0,1) or found not in (0,1):raise ValueError('invalid mincore/found bit')
        if not found:
            if code:raise ValueError('missing return cannot carry a value')
            state='MISSING_KERNEL_RETURN'
        elif code==0:state='NO_FOLIO_OBSERVED' if not bit else 'NULL_MINCORE_CONFLICT'
        elif code&~MASK==FOLIO:
            pfns.add(code&MASK);state='FOLIO_PRESENT_MINCORE_SET' if bit else 'FOLIO_PRESENT_MINCORE_CLEAR'
        elif code&~MASK==EXCEPTION:state='XARRAY_EXCEPTION'
        elif code==INVALID:state='INVALID_FOLIO'
        else:state='INVALID_ENCODING'
        counts[state]=counts.get(state,0)+1
    unknown=sum(v for k,v in counts.items() if k not in {'FOLIO_PRESENT_MINCORE_SET','FOLIO_PRESENT_MINCORE_CLEAR','NO_FOLIO_OBSERVED'})
    return dict(status='PARTIAL' if unknown else 'OBSERVED_NONATOMIC',pages=len(rows),
        state_counts=counts,unknown_pages=unknown,mincore_set_pages=int(rows[:,1].sum()),
        confirmed_pfn_union_bytes=len(pfns)*4096,complete_listed_pfn_union_bytes=None if unknown else len(pfns)*4096,
        snapshot_atomic=False,scope='PFNs observed during this chunk, not a simultaneous whole-file or sandbox total')


class VectorTests(unittest.TestCase):
    def test_shared_vmm_pages_exclude_daemons_and_count_triple_sharing_once(self):
        observed = {5: {1, 2, 3}, 6: {1, 2}, 7: {1, 4}, 8: {3, 4}}
        self.assertEqual(shared_vmm_bytes(observed, [5, 6, 7]), 8192)
        self.assertEqual(shared_vmm_bytes(observed, [5]), 0)
        self.assertIsNone(shared_vmm_bytes(observed, None))
        for pids in ([5, 9], [5, 5]):
            with self.assertRaises(ValueError):
                shared_vmm_bytes(observed, pids)

    def test_private_map_drain_handles_full_batch_and_drops_stale_tokens(self):
        class Call:
            def __init__(self,operation):self.operation=operation
            def __call__(self,*args):return self.operation(*args)
        batches=[([(0,5,FOLIO|11),(1,5,FOLIO|12)],0),([], -errno.ENOENT),
                 ([(0,5,FOLIO|99),(1,6,FOLIO|13)],-errno.ENOENT)]
        def drain(fd,first,cursor,keys,values,count,options):
            rows,rc=batches.pop(0)
            ctypes.cast(count,ctypes.POINTER(ctypes.c_uint32))[0]=len(rows)
            k=np.array([r[0] for r in rows],dtype='<u8');v=np.array([r[1:] for r in rows],dtype='<u8')
            ctypes.memmove(keys,k.ctypes.data,k.nbytes);ctypes.memmove(values,v.ctypes.data,v.nbytes)
            return rc
        lib=SimpleNamespace(bpf_map_lookup_batch=Call(lambda *_:None),bpf_map_lookup_and_delete_batch=Call(drain))
        reader=PfnBatchEntries(lib,1,dict(type='hash',bytes_key=8,bytes_value=16,flags=0,max_entries=2))
        keys,values=reader.read(np.arange(2,dtype='<u8'),5)
        self.assertEqual(keys.tolist(),[0,1]);self.assertEqual(values.tolist(),[FOLIO|11,FOLIO|12])
        self.assertEqual(reader.last_statistics['syscalls'],2)
        keys,values=reader.read(np.arange(2,dtype='<u8'),6)
        self.assertEqual(keys.tolist(),[1]);self.assertEqual(values.tolist(),[FOLIO|13])

    def test_all_states_boundaries_duplicates_and_random_rows_equal_scalar(self):
        rows=np.array([[0,0,0,0],[1,1,0,0],[2,0,1,0],[3,1,1,0],
            [4,1,1,FOLIO|17],[5,0,1,FOLIO|17],[6,1,1,FOLIO|MASK],[7,1,1,FOLIO],
            [8,0,1,EXCEPTION],[9,1,1,EXCEPTION|MASK],[10,1,1,INVALID],
            [11,0,1,INVALID|1],[12,1,1,FOLIO|EXCEPTION],[13,0,1,1]],dtype='<u8')
        rng=np.random.default_rng(20261210)
        for sample in (rows,rows[:0],rows[rng.integers(0,len(rows),MAX_CHUNK_PAGES)]):
            self.assertEqual(decode_rows(sample),scalar_decode(sample))
        self.assertEqual(row_pfns(rows),{0,17,MASK})
        for bad in ([0,2,1,0],[0,0,2,0],[0,1,0,FOLIO|1]):
            with self.assertRaises(ValueError):decode_rows(np.array([bad],dtype='<u8'))
        with self.assertRaises(ValueError):decode_rows(np.zeros((MAX_CHUNK_PAGES+1,4),dtype='<u8'))

    def test_cold_sparse_file_stays_cold_and_span_gap_boundaries(self):
        with tempfile.TemporaryFile() as stream:
            stream.truncate(513*2**20+1)
            first=resident_vector(stream.fileno(),513*2**20+1)
            self.assertEqual(resident_spans(first),[])
            self.assertFalse(resident_vector(stream.fileno(),513*2**20+1).any())
        vector=np.zeros(800,dtype=np.uint8);vector[[1,257,514,515]]=1
        self.assertEqual(resident_spans(vector),[(1,257),(514,2)])


class PoolTests(unittest.TestCase):
    def test_pin_upper_version_after_pause_and_reject_changes_during_scan(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            body = root / 'upper'
            body.touch()
            config = root / 'image.json'
            config.write_text(json.dumps(dict(upper=dict(data=str(body)))))
            (root / 'cgroup.procs').write_text('1\n')
            binding = SimpleNamespace(cgroup=root, proc_root=root, owned=lambda _: True)
            resumed = []

            def measure(name, pause, query):
                return parallel_calibration(binding, [config], root / name, process_query=lambda _: {1},
                                            file_query=query, pause=pause, resume=lambda: resumed.append(name))

            def read(row, _):
                self.assertEqual(row['size'], 4096)
                return {2}

            result = measure('valid', lambda: os.truncate(body, 4096), read)
            self.assertEqual(result['total_host_pfn_bytes'], 8192)
            with self.assertRaisesRegex(RuntimeError, 'changed during calibration'):
                measure('write', lambda: None, lambda *_: os.truncate(body, 8192))
            replacement = root / 'other'
            replacement.touch()
            with self.assertRaisesRegex(RuntimeError, 'objects changed'):
                measure('replaced', lambda: replacement.replace(body), read)
            self.assertEqual(resumed, ['valid', 'write', 'replaced'])

    def test_shared_file_chunks_reuse_probes_and_flush_after_resume(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);body=root/'body';body.touch();os.truncate(body,4*MAX_CHUNK_PAGES*4096)
            config=root/'image.json';config.write_text(json.dumps(dict(lowers=[dict(file=str(body))])))
            group=root/'group';group.mkdir();(group/'cgroup.procs').write_text('1\n')
            binding=SimpleNamespace(cgroup=group,proc_root=root,owned=lambda _:True)
            state=dict(paused=False,attaches=0,queries=0,closed=0);threads=set();barrier=threading.Barrier(2)
            class Query:
                def __init__(self,path,directory):self.fd=None;self.directory=directory;self.cleanup={}
                def attach(self):state['attaches']+=1
                def prepare_reuse(self):pass
                def is_alive(self):return True
                def enable_events(self,enabled):pass
                def bind(self,path,**_):
                    self.path=Path(path);self.fd=os.open(path,os.O_RDONLY);self.initial=file_identity(os.fstat(self.fd))
                def unbind(self):
                    if self.fd is not None:os.close(self.fd);self.fd=None
                def query_chunk(self,first,pages,*,persist):
                    assert state['paused'] and not persist
                    threads.add(threading.get_native_id());state['queries']+=1;barrier.wait(timeout=2)
                    rows=np.array([[first,1,1,FOLIO|7]],dtype='<u8')
                    return dict(status='OBSERVED_NONATOMIC',binary='unused',first_page=first),rows
                def close(self):state['closed']+=1
            def pause():state['paused']=True
            def resume():
                assert not list(root.glob('run-*/*/chunk-*.json'))
                assert not list(root.glob('run-*/*/chunk-*.bin'))
                state['paused']=False
            def after_resume(rows):
                self.assertFalse(state['paused'])
                return row_pfns(rows)
            with patch('host_backing_pfn_batch.HostFilePfnQuery',Query), patch('host_file_pfn_query.row_pfns',after_resume):
                pool=PfnProbePool(root/'probes',2)
                try:
                    for audit in (False,True):
                        with patch('host_backing_pfn_batch.prefilter_backing',return_value=dict(
                                resident_pages=4*MAX_CHUNK_PAGES,spans=[(0,4*MAX_CHUNK_PAGES)],prefilter_ns=1)):
                            result=parallel_calibration(binding,[config],root/f'run-{audit}',
                                probe_pool=pool,process_query=lambda _:{1},pause=pause,resume=resume,audit=audit)
                        self.assertEqual(result['total_host_pfn_bytes'],2*4096)
                        self.assertIn('union_after_resume',result['stages_ns'])
                        self.assertEqual(bool(result['raw_binary_bytes']),audit)
                        # Move completed artifacts outside the next window's assertion.
                        (root/f'run-{audit}').rename(root/f'finished-{audit}')
                    self.assertEqual(state['attaches'],2);self.assertEqual(len(threads),2)
                finally:pool.close()
            self.assertEqual(state['closed'],2);self.assertEqual(state['queries'],8)

    def test_cold_pages_skip_all_queries_and_failures_resume(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);body=root/'body';body.touch();os.truncate(body,2**30)
            config=root/'image.json';config.write_text(json.dumps(dict(lowers=[dict(file=str(body))])))
            group=root/'group';group.mkdir();(group/'cgroup.procs').write_text('1\n')
            binding=SimpleNamespace(cgroup=group,proc_root=root,owned=lambda _:True)
            pool=SimpleNamespace(wait_ready=lambda:None,enable_events=lambda _:None,
                release_files=lambda:None,
                chunk=lambda *_a,**_kw:self.fail('all-cold backing reached the PFN query'))
            events=[]
            result=parallel_calibration(binding,[config],root/'cold',probe_pool=pool,
                process_query=lambda _:{1},pause=lambda:events.append('pause'),resume=lambda:events.append('resume'))
            self.assertEqual(result['files'][0]['resident_pages'],0)
            self.assertEqual(result['files'][0]['queried_pages'],0)
            self.assertEqual(result['files'][0]['cold_pages_skipped'],2**30//4096)
            self.assertFalse(list((root/'cold').rglob('*.bin')))
            with patch('host_backing_pfn_batch.prefilter_backing',side_effect=ValueError('changed inode')):
                with self.assertRaisesRegex(ValueError,'changed inode'):
                    parallel_calibration(binding,[config],root/'bad',probe_pool=pool,
                        process_query=lambda _:{1},pause=lambda:events.append('pause'),resume=lambda:events.append('resume'))
            self.assertEqual(events,['pause','resume','pause','resume'])
