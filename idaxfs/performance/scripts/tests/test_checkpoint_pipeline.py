"""A failed backend seal cannot resume execution with an uncertain upper."""
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
ROOT=Path(__file__).resolve().parents[3]
sys.path[:0]=[str(ROOT/'performance/scripts'),str(ROOT/'benchmarks/support'),str(ROOT/'linux/qemu')]
from native_stages import Session


class PipelineTests(unittest.TestCase):
    def test_uncertain_backend_is_paused_but_before_seal_error_thaws(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory);(path/'upper.data').write_bytes(b'confirmed data')
            (path/'image.json').write_text(json.dumps(dict(upper=dict(data=str(path/'upper.data')))))
            for point in ('before-seal','backend'):
                with self.subTest(point=point):
                    calls=[];session=Session.__new__(Session)
                    session.diagnostic=session.trace_freeze=False;session.system='native'
                    session.call=lambda op,**kw:calls.append(op) or dict(elapsed_ns=0)
                    session.guest=SimpleNamespace(vm=SimpleNamespace(qmp=SimpleNamespace(execute=lambda op:calls.append(op))))
                    def backend(op):raise OSError('injected backend')
                    session.backend=SimpleNamespace(directory=path,call=backend)
                    if point=='before-seal':
                        def boundary(name):raise OSError('injected before seal')
                        session.checkpoint_boundary=boundary
                    with self.assertRaises(OSError):session.checkpoint([],1,hold_frozen=True)
                    self.assertEqual(calls,['freeze','thaw'] if point=='before-seal' else ['freeze','stop'])
                    self.assertEqual(getattr(session,'checkpoint_broken',False),point=='backend')


if __name__=='__main__':unittest.main()
