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
    def test_compact_initial_table_reuses_one_durable_file_and_rejects_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def call(operation, **kwargs):
                return dict(identity=dict(epoch=1), length=1 << 30) if operation == 'memory_identity' else {}
            ctl = MemoryCheckpoint(root/'checkpoint', types.SimpleNamespace(call=call), root/'catalog', 'unused')
            table = dict(length=1 << 30, generation=1, range_version=2, compact_extents=True,
                         extents=[(0, 0, 1 << 30, 0, 1, 1)])
            source = root/'table.json'
            source.write_text(json.dumps(table))
            ctl.prepare('base', table=table, table_path=source)
            base = Path(ctl.runtime_base)
            self.assertEqual(source.stat().st_ino, base.stat().st_ino)
            self.assertEqual(base.stat().st_nlink, 2)
            ctl.prepare('base', table=table, table_path=source)
            with self.assertRaises(ValueError):
                ctl.prepare('base', table=dict(table, generation=2), table_path=source)
            source.unlink()
            self.assertEqual(read_memory_root(base)['extents'], [[0, 0, 1 << 30, 0, 1, 1]])

    def test_incremental_roots_replay_and_failed_publication_releases_pool(self):
        with tempfile.TemporaryDirectory(dir='/dev/shm') as directory:
            root=Path(directory)
            source=root/'pool';source.write_bytes(b'P'*8192);source.chmod(0o400)
            pool=types.SimpleNamespace(path=source,length=8192,sealed=True,layer=2)
            epoch=1
            def call(operation, **kwargs):
                if operation=='memory_identity':return dict(identity=dict(epoch=epoch),length=8192)
                return {}
            ctl=MemoryCheckpoint(root/'checkpoint',types.SimpleNamespace(call=call),root/'catalog','unused')
            base=dict(length=8192,generation=1,extents=[dict(logical=0,offset=0,length=8192,binding=0,generation=1)])
            ctl.prepare('base',table=base)
            binding=dict(offset=4096,index=1,generation=9,layer=2,length=8192,
                         device=source.stat().st_dev,inode=source.stat().st_ino)
            before=set(Path('/dev/shm').glob('idax-memory-*'))
            with patch('memory_checkpoint.durable_many',side_effect=OSError('injected first write')):
                with self.assertRaises(OSError):ctl.publish(2,'base',pool,binding,[4096],[4096])
            self.assertEqual(set(Path('/dev/shm').glob('idax-memory-*')),before)
            retained=[]
            try:
                for generation in (2,3,4):
                    if generation>2:
                        epoch+=1;ctl.prepare('base')
                    logical=4096 if generation%2==0 else 0
                    ack=ctl.publish(generation,'base',pool,binding,[logical],[logical])
                    retained.append(Path(ack['pool']))
                    self.assertEqual(ctl.publish(generation,'base',pool,binding,[logical],[logical]),ack)
                    restored=read_memory_root(ctl.directory/f'root-{generation}.json')
                    self.assertEqual(restored['generation'],generation)
                    self.assertEqual(restored['length'],8192)
                    self.assertLess(ack['description_bytes'],3000)
                    from runtime_table import RuntimeTable
                    expected=RuntimeTable(base)
                    for prior in range(2,generation+1):
                        offset=4096 if prior%2==0 else 0
                        expected.apply(dict(length=8192,generation=prior,extents=[dict(logical=offset,
                            offset=binding['offset']+offset,length=4096,binding=1,generation=9)]))
                    self.assertEqual(restored,expected.export())
            finally:
                for path in retained:path.unlink(missing_ok=True)

    def test_completion_wait_identity_error_and_deadline(self):
        ctl=object.__new__(MemoryCheckpoint)
        calls=[]
        def call(operation, **kwargs):
            calls.append((operation,kwargs))
            return dict(state='durable',request_id='request')
        ctl.service=types.SimpleNamespace(call=call)
        self.assertEqual(ctl.wait_durable('request')['state'],'durable')
        self.assertEqual(calls[0][0],'memory_wait')
        self.assertLessEqual(calls[0][1]['timeout_ms'],1000)
        with self.assertRaises(ValueError):ctl.wait_durable('stale')
        with self.assertRaises(TimeoutError):ctl.wait_durable('request',timeout=0)
        ctl.service=types.SimpleNamespace(call=lambda *a,**kw:dict(state='failed',request_id='request',error='injected'))
        with self.assertRaisesRegex(RuntimeError,'injected'):ctl.wait_durable('request')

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
