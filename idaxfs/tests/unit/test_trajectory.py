"""Online STAGE owns the control stream until it drains, including failures."""
from pathlib import Path
import sys
import threading
import types
import unittest
from unittest import mock

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())
sys.path.insert(0, str(ROOT / 'benchmarks/support'))
import continuous


class FastEvent:
    def __init__(self):
        self.event = threading.Event()

    def wait(self, timeout):
        return self.event.wait(.001)

    def set(self):
        self.event.set()


class TrajectoryTests(unittest.TestCase):
    def trajectory(self, run):
        trajectory = continuous.Trajectory.__new__(continuous.Trajectory)
        trajectory.lib = types.SimpleNamespace(trace_run=run)
        trajectory.handle = None
        trajectory.mode, trajectory.control, trajectory.view = 'sustained', None, None
        trajectory.emit = lambda *args: None
        trajectory.active_seconds = trajectory.elapsed_seconds = 0
        trajectory.prepare_drain_ms = trajectory.last_prepare_drain_ms = 0
        return trajectory

    def test_stage_finishes_before_return_and_drain_is_accounted(self):
        entered, released, finished = threading.Event(), threading.Event(), threading.Event()
        def prepare():
            entered.set()
            self.assertTrue(released.wait(2))
            finished.set()
        def run(*args):
            self.assertTrue(entered.wait(2))
            timer = threading.Timer(.03, released.set)
            timer.start()
            self.addCleanup(timer.join)
            return 0
        trajectory = self.trajectory(run)
        with mock.patch.object(continuous, 'threading', types.SimpleNamespace(Event=FastEvent, Thread=threading.Thread)):
            trajectory.run(1, 2, prepare)
        self.assertTrue(finished.is_set())
        self.assertGreaterEqual(trajectory.last_prepare_drain_ms, 10)
        self.assertEqual(trajectory.prepare_drain_ms, trajectory.last_prepare_drain_ms)
        self.assertGreaterEqual(trajectory.elapsed_seconds * 1000, trajectory.prepare_drain_ms)
        self.assertEqual(trajectory.active_seconds, 1)

    def test_stage_error_is_reported_after_worker_drains(self):
        entered = threading.Event()
        def prepare():
            entered.set()
            raise RuntimeError('injected stage failure')
        def run(*args):
            self.assertTrue(entered.wait(2))
            return 0
        trajectory = self.trajectory(run)
        with mock.patch.object(continuous, 'threading', types.SimpleNamespace(Event=FastEvent, Thread=threading.Thread)):
            with self.assertRaisesRegex(RuntimeError, 'injected stage failure'):
                trajectory.run(1, 2, prepare)


if __name__ == '__main__':
    unittest.main()
