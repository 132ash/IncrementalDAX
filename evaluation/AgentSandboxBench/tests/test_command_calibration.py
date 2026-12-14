"""Command calibration must retain warmup evidence without counting it."""
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from evaluation.rollout.vm.guest_shell import PersistentBash
from evaluation.rollout.overhead import Controls, PROBES, summary


class CalibrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_controls_use_the_real_bash_and_balance_probe_positions(self):
        events = []
        with tempfile.TemporaryDirectory() as tmp:
            shell = PersistentBash(tmp, {'PATH': os.environ['PATH']})
            self.addCleanup(shell.close)

            async def create(_):
                events.append('start')
                return 'owned'

            async def execute(sid, step):
                self.assertEqual(sid, 'owned')
                return dict(shell.run(step['command'], step['timeout']), rpc_ns=45)

            async def delete(sid):
                events.append('delete')

            async def milestone(label, **kwargs):
                events.append(label)

            transport = SimpleNamespace(endpoints={'owned':SimpleNamespace(shell_pid=5)},
                                        _rpc=lambda *_: dict(shell_pid=5))
            backend = SimpleNamespace(shell=transport, create=create, exec=execute, delete=delete)
            result = await Controls(backend, SimpleNamespace(milestone=milestone), samples=4, warmup=1).run({}, {})
        self.assertEqual(events, ['start','before_final_retire','delete'])
        rows = result['probe_samples']
        self.assertEqual(len(rows), 5*len(PROBES))
        self.assertEqual({row['probe'] for row in rows[4::4]}, set(PROBES))
        for row in rows:
            if row['warmup']:
                row['rpc_ns'] = 10**15
        values = summary(rows)
        self.assertEqual(values['small']['n'], 4)
        self.assertEqual(values['large']['rpc_ns']['max'], 45)
        self.assertEqual(values['empty']['stdout_bytes'], 0)
        self.assertIsNone(values['ping']['guest_ns'])

    def test_missing_diagnostics_are_not_zero(self):
        with self.assertRaises(ValueError):
            summary([])
