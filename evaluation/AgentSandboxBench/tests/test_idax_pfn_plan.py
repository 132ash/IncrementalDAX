import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from host_rootfs_layers import backing_inventory, live_image_config
from host_backing_pfn_batch import pfn_ledger,parallel_calibration
from vmm_page_evidence import dax_aperture, layout


class NativePfnTests(unittest.TestCase):
    def test_overlaybd_relative_paths_use_runtime_alias_lexical_base(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);real=root/'deep/nested/service';real.mkdir(parents=True)
            alias=root/'short';alias.symlink_to(real,target_is_directory=True)
            body=root/'body';body.write_bytes(b'a'*4096)
            config=alias/'image.json'
            config.write_text(json.dumps(dict(lowers=[dict(file='../body')])))
            rows=backing_inventory([config]);self.assertEqual(rows[0]['inode'],body.stat().st_ino)

    def test_ram_catalog_before_restore_and_parallel_pause_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);catalog=root/'repo/catalog/records';catalog.mkdir(parents=True)
            layers=root/'repo/managed-layers';layers.mkdir()
            body=layers/'sha256_abc.overlaybd.commit';body.write_bytes(b'a'*4096)
            record=catalog/'snap.json';record.write_text(json.dumps(dict(committed=dict(rootfs_layers=[],memory_layers=[dict(digest='sha256:abc',size=4096)]))))
            mem=root/'mem_image.json';mem.write_text(json.dumps(dict(lowers=[{'file':str(body)}],upper={})))
            rows=backing_inventory([record,mem]);self.assertEqual(len(rows),1)
            self.assertEqual(rows[0]['categories'],['ram_snapshot_backing'])
            group=root/'group';group.mkdir();(group/'cgroup.procs').write_text('1\n')
            binding=SimpleNamespace(cgroup=group,proc_root=root,owned=lambda _:True)
            events=[]
            def pause():events.append('pause')
            def resume():events.append('resume')
            def query(row,directory):
                self.assertEqual(events,['pause']);return {2,3}
            value=parallel_calibration(binding,[record,mem],root/'good',process_query=lambda p:{1,2},file_query=query,pause=pause,resume=resume)
            self.assertEqual(value['total_host_pfn_bytes'],3*4096);self.assertEqual(events,['pause','resume'])
            events.clear()
            def fail(*_):raise RuntimeError('query failed')
            with self.assertRaises(RuntimeError):parallel_calibration(binding,[record],root/'bad',process_query=lambda p:{1},file_query=fail,pause=pause,resume=resume)
            self.assertEqual(events,['pause','resume'])

    def test_probe_attaches_before_pause_and_exits_after_resume(self):
        import numpy as np
        from host_file_pfn_query import file_identity,FOLIO
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);body=root/'body';body.write_bytes(b'x'*4096)
            config=root/'image.json';config.write_text(json.dumps(dict(lowers=[dict(file=str(body))])))
            group=root/'group';group.mkdir();(group/'cgroup.procs').write_text('1\n')
            binding=SimpleNamespace(cgroup=group,proc_root=root,owned=lambda _:True);events=[]
            class Query:
                def __init__(self,path,directory,**_):
                    self.directory=Path(directory);self.fd=None;self.cleanup={}
                def attach(self):events.append('attach')
                def prepare_reuse(self):pass
                def is_alive(self):return True
                def enable_events(self,enabled):pass
                def bind(self,path,**_):
                    self.path=Path(path);self.fd=os.open(path,os.O_RDONLY);self.initial=file_identity(os.fstat(self.fd))
                def unbind(self):
                    if self.fd is not None:os.close(self.fd);self.fd=None
                def query_chunk(self,first,pages,*,persist):
                    self_test.assertEqual(events,['attach','pause']);events.append('query')
                    return dict(status='OBSERVED_NONATOMIC',binary=None),np.array([[first,1,1,FOLIO|9]],dtype='<u8')
                def close(self):events.append('close')
            self_test=self
            with patch('host_backing_pfn_batch.HostFilePfnQuery',Query):
                parallel_calibration(binding,[config],root/'out',workers=1,process_query=lambda p:{4},pause=lambda:events.append('pause'),resume=lambda:events.append('resume'))
            self.assertEqual(events,['attach','pause','query','resume','close'])

    def test_live_roots_inode_union_and_aperture(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);body=root/'body';body.write_bytes(b'a'*4096)
            configs=[]
            for n in range(2):
                cwd=root/str(n)/'cwd';native=cwd/'native';native.mkdir(parents=True)
                alias=native/'body';os.link(body,alias)
                index=native/'root.json';index.write_text(json.dumps(dict(sources=[{'path':str(alias)}],nodes=[])))
                config=native/'image.json';config.write_text(json.dumps(dict(nativeIndex=str(index),upper={})))
                stale=cwd/'idax-restored';stale.mkdir();(stale/'image.json').write_text('invalid stale root')
                self.assertEqual(live_image_config(cwd.parent),config)
                configs.extend((config,stale/'image.json'))
            inventory=backing_inventory(configs)
            self.assertEqual(len(inventory),3)
            bodies=[r for r in inventory if 'idax_native_body' in r['categories']]
            self.assertEqual(len(bodies),1)
            ledger=pfn_ledger([{1,2},{2,3}],[(bodies[0],{3,4}),({'categories':['ram_snapshot_backing']},{4,5})],guest_file_pfns={2,3})
            self.assertEqual(ledger['total_host_pfn_bytes'],5*4096)
            self.assertEqual(ledger['file_cache_pfn_bytes'],3*4096)
            self.assertEqual(ledger['ram_snapshot_backing_pfn_bytes'],2*4096)
            self.assertIsNone(pfn_ledger([],[])['file_cache_pfn_bytes'])
        region=dict(start=0,end=1<<30,permissions='r--p',inode=0)
        self.assertTrue(dax_aperture(region))
        self.assertFalse(dax_aperture(dict(region,inode=1)))
        rows,count=layout([region],[])
        self.assertEqual(count,0)
        self.assertIsNone(rows[0]['row_offset'])
