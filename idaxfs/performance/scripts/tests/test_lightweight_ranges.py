"""Range continuation, immutable epochs and mixed-source decoding."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[3]
sys.path[:0]=[str(ROOT/'linux/qemu'),str(ROOT/'benchmarks/support')]
import catalog_query as wire
from native_catalog import NativeCatalog


def row(ino=1,logical=0,binding=2):
    return wire.RANGE.pack(ino,3,16384,logical,65536+logical,4096,binding,7)


class RangesTests(unittest.TestCase):
    def catalog(self,replies):
        class Guest:
            def call(self,op,**request):
                self.last=(op,request)
                return replies.pop(0)
        bindings=type('Bindings',(),dict(backend=None,guest=Guest()))()
        return NativeCatalog(bindings)

    def test_split_inode_keeps_source_boundaries_and_skipped_holes(self):
        replies=[wire.reply(row(),dict(ino=1,page=1,epoch=4,visited=1)),
                 wire.reply(row(logical=8192,binding=4)+row(ino=3),
                            dict(ino=(1<<64)-1,page=0,epoch=4,visited=2))]
        catalog=self.catalog(replies)
        files,metrics,epoch=catalog.current_ranges(1)
        self.assertEqual(epoch,4)
        self.assertEqual([f['ino'] for f in files],[1,3])
        self.assertEqual([(e['logical'],e['binding']) for e in files[0]['extents']],[(0,2),(8192,4)])
        self.assertEqual(catalog.bindings.guest.last[1]['page'],1)

    def test_empty_bounded_batch_can_advance_past_unshareable_members(self):
        catalog=self.catalog([wire.reply(b'',dict(ino=1025,page=0,epoch=4,visited=1024)),
            wire.reply(row(ino=1026),dict(ino=(1<<64)-1,page=0,epoch=4,visited=1))])
        self.assertEqual(catalog.current_ranges(1)[0][0]['ino'],1026)

    def test_changed_epoch_and_nonprogressing_cursor_are_rejected(self):
        for second in (dict(ino=2,page=0,epoch=5),dict(ino=1,page=1,epoch=4)):
            catalog=self.catalog([wire.reply(row(),dict(ino=1,page=1,epoch=4)),wire.reply(b'',second)])
            with self.assertRaises(ValueError):catalog.current_ranges(1)

    def test_overlapping_and_malformed_ranges_are_rejected(self):
        for data in (row()[:-1],row()+row(),row(ino=2)+row(ino=1),
                     wire.RANGE.pack(1,3,4097,4096,0,4096,2,7)):
            with self.assertRaises(ValueError):wire.range_files(data)

    def test_handoff_consumes_exported_sources_without_file_record_lookup(self):
        catalog=self.catalog([wire.reply(row(),dict(ino=(1<<64)-1,page=0,epoch=4,
            visited=1,elapsed_ns=1))])
        original=catalog.bindings.guest.call
        calls=[]
        def call(op,**request):
            calls.append(op)
            if op=='catalog-range-handoff':
                self.assertEqual(request['epoch'],4)
                return dict(rows=[dict(installed=1)],elapsed_ns=1)
            return original(op,**request)
        catalog.bindings.guest.call=call
        with patch('native_memory.prefault',return_value={}),patch.object(catalog.records,'get',side_effect=AssertionError):
            result=catalog.handoff_ranges()
        self.assertEqual(calls,['catalog-ranges','catalog-range-handoff'])
        self.assertEqual(result['bytes'],4096)
        self.assertEqual(result['handle_opens'],0)


if __name__=='__main__':unittest.main()
