import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from page_chain_audit import coordinates
from vmm_page_evidence import guest_file_pfn_set


class PageChainTests(unittest.TestCase):
    def test_ram_mmio_hole_and_dax_source_window(self):
        mappings=[dict(size=3*2**30,base_host_virt_addr=4096),dict(size=5*2**30,base_host_virt_addr=65536)]
        self.assertEqual(coordinates({'gpa':2**32},mappings,8192)['hva'],65536)
        with self.assertRaises(ValueError):coordinates({'gpa':3*2**30},mappings,8192)
        dax=dict(hva=999*4096,state=dict(aperture=1<<40,capacity=1<<39,
            bindings=[dict(index=0,device=7,inode=8,offset=0,length=4096,file_offset=8192)],
            windows={'w':dict(index=0,offset=1<<30,length=4096,source=0)}))
        value=coordinates({'gpa':(1<<40)+(1<<30)},mappings,8192,dax)
        self.assertEqual((value['source_inode'],value['source_offset']),(8,8192))
        self.assertEqual(value['source_index'],0)
        with tempfile.TemporaryDirectory() as temp:
            proc=Path(temp);(proc/'1').mkdir()
            with (proc/'1/pagemap').open('wb') as stream:
                stream.seek(16*8);stream.write(struct.pack('<Q',(1<<63)|42))
            self.assertEqual(guest_file_pfn_set(1,[(2**32//4096,1)],mappings,8192,proc),{42})
