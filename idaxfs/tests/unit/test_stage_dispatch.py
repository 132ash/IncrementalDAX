"""Prepared checkpoints drain maintenance; runtime preparation keeps it live."""
from pathlib import Path
import sys
import types
import unittest
from unittest import mock

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())
sys.path.insert(0, str(ROOT / 'benchmarks/support'))
from transaction import prepare_stage_handoff


class StageDispatchTests(unittest.TestCase):
    def test_explicit_preparation_drains_before_export_and_accounts_handoff(self):
        order = []
        status, previous = object(), object()
        handoff = dict(ranges=[(0, 0, 8192)])
        def finalize(*, compact):
            self.assertTrue(compact)
            order.append('drained')
            return status
        def prepare(actual, generation, old):
            self.assertIs(actual, status)
            self.assertEqual(generation, 2)
            self.assertIs(old, previous)
            self.assertEqual(order, ['drained'])
            order.append('prepared')
            return handoff
        stage = types.SimpleNamespace(finalize=finalize, metrics=dict(
            handoff_calls=0, handoff_pages=0, handoff_ms=0, handoff_cpu_seconds=0))
        result = prepare_stage_handoff(stage, types.SimpleNamespace(prepare_handoff=prepare),
            2, previous, mode='prepared')
        self.assertIs(result, handoff)
        self.assertEqual(order, ['drained', 'prepared'])
        self.assertEqual(stage.metrics['handoff_calls'], 1)
        self.assertEqual(stage.metrics['handoff_pages'], 2)
        self.assertGreater(stage.metrics['handoff_ms'], 0)
        self.assertGreaterEqual(stage.metrics['handoff_cpu_seconds'], 0)

    def test_runtime_keeps_worker_live_and_rejects_unknown_mode(self):
        stage, controller, previous = mock.Mock(), mock.Mock(), object()
        result = prepare_stage_handoff(stage, controller, 3, previous, mode='runtime')
        stage.prepare_handoff.assert_called_once_with(controller, 3, previous)
        stage.finalize.assert_not_called()
        self.assertIs(result, stage.prepare_handoff.return_value)
        with self.assertRaisesRegex(ValueError, 'unknown checkpoint preparation mode'):
            prepare_stage_handoff(stage, controller, 3, previous, mode='unknown')
        controller.prepare_handoff.assert_not_called()


if __name__ == '__main__':
    unittest.main()
