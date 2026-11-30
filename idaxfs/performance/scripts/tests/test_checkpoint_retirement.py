"""Only live catalog sections can prove a device binding is retained."""
from copy import deepcopy
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'linux/qemu'))
from native_catalog import NativeCatalog


class RetirementTests(unittest.TestCase):
    def test_missing_retired_or_reused_binding_requires_device_query(self):
        catalog=NativeCatalog.__new__(NativeCatalog)
        rows=[dict(index=1,generation=7,refs=0),dict(index=2,generation=9,refs=0)]
        catalog.bindings=SimpleNamespace(manager=SimpleNamespace(bindings=rows))
        original=deepcopy(rows)
        for sections,expected in [
            ({(1,7,0):1,(2,9,0):1},True),
            ({(1,7,0):1},False),
            ({(1,7,0):1,(2,8,0):1},False),
            ({(1,7,0):1,(2,9,0):0},False),
            ({(1,7,0):1,(2,9,0):0,(2,9,1):1},True),
        ]:
            with self.subTest(sections=sections):
                catalog.sections=sections
                self.assertEqual(catalog.all_bindings_referenced(),expected)
                self.assertEqual(rows,original)


if __name__=='__main__':unittest.main()
