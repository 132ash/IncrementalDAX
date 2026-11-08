import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'linux/qemu'))
from memory_checkpoint import MemoryCheckpoint, read_memory_root


class MemoryPublicationTests(unittest.TestCase):
    def test_partial_description_publication_replays_and_retains_identity(self):
        with tempfile.TemporaryDirectory(dir='/dev/shm') as directory:
            root = Path(directory)
            source = root / 'pool'
            source.write_bytes(b'P' * 8192)
            source.chmod(0o400)
            pool = types.SimpleNamespace(path=source, length=8192, sealed=True, layer=2)
            calls = []
            def call(operation, **kwargs):
                calls.append(operation)
                if operation == 'memory_identity':
                    return dict(identity=dict(epoch=1), length=8192)
                if operation == 'prepare':
                    self.assertEqual(kwargs['epoch'], 2)
                    return dict(identity=dict(epoch=2))
                if operation == 'memory_preload':
                    return dict(loads=0)
                self.assertEqual(operation, 'memory_cut')
                return dict(q_created_during_cut=0)
            ctl = MemoryCheckpoint(root / 'checkpoint', types.SimpleNamespace(call=call), root / 'catalog', 'unused')
            ctl.prepare('base')
            binding = dict(offset=0, index=1, generation=9, layer=2, length=8192,
                           device=source.stat().st_dev, inode=source.stat().st_ino)
            table = dict(length=8192, generation=2, extents=[])
            replace = Path.replace
            def fail_root(path, target):
                if target.name == 'root-2.json':
                    raise OSError('injected root rename')
                return replace(path, target)
            retained = None
            try:
                with patch.object(Path, 'replace', fail_root), self.assertRaises(OSError):
                    ctl.publish(2, 'base', pool, binding, [[0,8192]], [[0,8192]], table,
                                compact=True, membership_revision=2)
                task = json.loads((ctl.directory / 'memory-2.json').read_text())
                retained = Path(task['pool'])
                self.assertEqual(retained.stat().st_ino, source.stat().st_ino)
                self.assertNotIn('memory_cut', calls)
                args = (2, 'base', pool, binding, [[0,8192]], [[0,8192]], table)
                ack = ctl.publish(*args, compact=True, membership_revision=2)
                self.assertEqual(ctl.publish(*args, compact=True, membership_revision=2), ack)
                self.assertEqual(read_memory_root(ctl.directory / 'root-2.json'), table)
                self.assertEqual(calls.count('prepare'), 1)
                with self.assertRaises(ValueError):
                    ctl.publish(2, 'base', pool, dict(binding, inode=binding['inode'] + 1),
                                [[0,8192]], [[0,8192]], table, compact=True, membership_revision=2)
                with self.assertRaises(ValueError):
                    ctl.publish(*args, compact=True, membership_revision=3)
                source.unlink()
                source.write_bytes(b'Q' * 8192)
                with self.assertRaises(ValueError):
                    ctl.publish(*args, compact=True, membership_revision=2)
            finally:
                if retained:
                    retained.unlink(missing_ok=True)


if __name__ == '__main__':
    unittest.main()
