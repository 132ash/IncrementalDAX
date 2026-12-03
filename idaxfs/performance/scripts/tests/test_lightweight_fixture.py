import importlib.util
from pathlib import Path
import struct
import tempfile
import unittest

spec=importlib.util.spec_from_file_location('lightweight_fixture',Path(__file__).parents[1]/'lightweight_fixture.py')
fixture=importlib.util.module_from_spec(spec);spec.loader.exec_module(fixture)


class RelocatedDisk(unittest.TestCase):
    def test_sparse_sources_preserve_disk_and_exact_spacing(self):
        original=fixture.SIZES
        fixture.SIZES=[4096,16384,65536]
        try:
            for scattered in (False,True):
                with tempfile.TemporaryDirectory() as name:
                    root=Path(name);raw=root/'raw';packed=root/'packed';packed.mkdir()
                    header=bytearray(4096);struct.pack_into('<Q',header,0,0x00020100544d534c)
                    (packed/'base.data').write_bytes(header)
                    data=bytearray(b'Z'*(1<<20));rows=[]
                    for n,size in enumerate(fixture.SIZES):
                        begin=(n+1)*(128<<10);data[begin:begin+size]=bytes([65+n])*size
                        rows.append(dict(file='lightweight-k2/'+str(n),size=size,
                            extents=[dict(logical=0,physical=begin,length=size)]))
                    raw.write_bytes(data)
                    result=fixture.relocate(raw,packed,rows,scattered)
                    self.assertEqual(result['disk_compared_bytes'],len(data))
                    positions=[r['offset'] for r in result['coordinates']]
                    self.assertEqual(positions[1]-positions[0],2<<20 if scattered else 4096)
                    self.assertEqual(positions[2]-positions[1],2<<20 if scattered else 16384)
                    with (packed/'base.data').open('rb') as stream:
                        for n,row in enumerate(result['coordinates']):
                            stream.seek(row['offset'])
                            self.assertEqual(stream.read(row['length']),bytes([65+n])*fixture.SIZES[n])
        finally:fixture.SIZES=original


if __name__=='__main__':unittest.main()
