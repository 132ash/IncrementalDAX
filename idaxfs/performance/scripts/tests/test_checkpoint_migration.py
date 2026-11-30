"""Direct file migration ownership, durable completion and failure cleanup."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'linux/qemu'))
from native_memory import migrate_file


class MigrationTests(unittest.TestCase):
    def test_both_directions_and_fd_lifetime(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'ram.state';fds=[];calls=[]
            def execute(command,args,fd=None):
                calls.append(command)
                if command=='getfd':fds.append(fd)
                elif command=='migrate':os.write(fds[-1],b'complete VM state')
                elif command=='migrate-incoming':self.assertEqual(os.read(fds[-1],64),b'complete VM state')
            guest=type('Guest',(),dict(vm=type('VM',(),dict(qmp=type('QMP',(),dict(execute=staticmethod(execute)))()))()))()
            with patch('native_memory.wait_migration',return_value={'status':'completed'}):
                migrate_file(guest,path);migrate_file(guest,path,True)
            self.assertEqual(calls,['getfd','migrate','getfd','migrate-incoming'])
            for fd in fds:
                with self.assertRaises(OSError):os.fstat(fd)
            self.assertEqual(path.read_bytes(),b'complete VM state')

    def test_rejected_transfer_closes_both_owners(self):
        with tempfile.TemporaryDirectory() as directory:
            fds=[];calls=[]
            def execute(command,args,fd=None):
                calls.append(command)
                if command=='getfd':fds.append(fd)
                elif command=='migrate':raise RuntimeError('injected failure')
            guest=type('Guest',(),dict(vm=type('VM',(),dict(qmp=type('QMP',(),dict(execute=staticmethod(execute)))()))()))()
            with self.assertRaisesRegex(RuntimeError,'injected'):
                migrate_file(guest,Path(directory)/'ram.state')
            self.assertEqual(calls,['getfd','migrate','closefd'])
            with self.assertRaises(OSError):os.fstat(fds[0])

    def test_writeback_finishes_before_durable_acknowledgement(self):
        with tempfile.TemporaryDirectory() as directory:
            events=[];fd=[]
            def execute(command,args,descriptor=None):
                if command=='getfd':fd.append(descriptor)
                if command=='migrate':os.write(fd[0],b'confirmed memory state')
            guest=SimpleNamespace(memory_writeback=True,vm=SimpleNamespace(qmp=SimpleNamespace(execute=execute)))
            worker=SimpleNamespace(close=lambda:events.append('joined') or dict(thread_alive=False))
            with patch('migration_writeback.Writeback',return_value=worker), \
                 patch('native_memory.wait_migration',side_effect=lambda q:events.append('migration-complete') or {}), \
                 patch('native_memory.os.fsync',side_effect=lambda fd:events.append('durable')):
                state,stats=migrate_file(guest,Path(directory)/'ram.state')
            self.assertEqual(events,['migration-complete','joined','durable'])
            self.assertFalse(stats['writeback']['thread_alive'])
            with self.assertRaises(OSError):os.fstat(fd[0])


if __name__=='__main__':unittest.main()
