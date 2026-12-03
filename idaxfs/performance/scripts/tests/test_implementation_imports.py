"""Late imports must stay in the selected snapshot despite path changes."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[3]


class ImportSelectionTests(unittest.TestCase):
    def test_common_path_cannot_replace_selected_algorithm_or_supply_missing_one(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);selected=root/'selected';common=root/'common'
            selected.mkdir();common.mkdir()
            (selected/'catalog_wire.py').write_text('value="selected"\n')
            (common/'catalog_wire.py').write_text('value="current"\n')
            (common/'catalog_query.py').write_text('value="current"\n')
            code='''
import sys
sys.path.insert(0,sys.argv[1])
from implementation_imports import install
install(sys.argv[2])
sys.path.insert(0,sys.argv[3])
import catalog_wire
assert catalog_wire.value=='selected'
try:import catalog_query
except ModuleNotFoundError:pass
else:raise AssertionError('missing frozen module fell through to current code')
'''
            subprocess.run([sys.executable,'-c',code,str(ROOT/'benchmarks/support'),str(selected),str(common)],check=True)
