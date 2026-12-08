"""Wire ownership, validation and full coverage across bounded FD payloads."""
import fcntl
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'linux/qemu'))
from native_memory import prefault, PREFAULT_HEADER, PREFAULT_ROW, F_GET_SEALS


class Wire:
    def __init__(self, fail=False):
        self.rows=[]; self.fds=[]; self.commands=[]; self.fail=fail

    def execute(self, command, args=None, fd=None):
        self.commands.append(command)
        if command=='getfd':
            self.fds.append(fd)
            data=os.pread(fd, os.fstat(fd).st_size, 0)
            magic, version, count=PREFAULT_HEADER.unpack_from(data)
            assert (magic, version)==(b'IDAXPFT1', 1)
            assert len(data)==16+count*32
            assert fcntl.fcntl(fd, F_GET_SEALS) & 8
            self.chunk=[PREFAULT_ROW.unpack_from(data,16+n*32) for n in range(count)]
        elif command=='x-idax-prefault-data':
            if self.fail:raise RuntimeError('injected preparation failure')
            self.rows.extend(self.chunk)
            return dict(bytes=sum(r[3] for r in self.chunk),ranges=len(self.chunk),calls=1,**{'elapsed-ns':1})


class WireTests(unittest.TestCase):
    def guest(self, wire):
        return type('Guest',(),dict(prefault_fd=True,vm=type('VM',(),dict(qmp=wire))()))()

    def test_multiple_chunks_preserve_coordinates_and_release_fds(self):
        wire=Wire()
        rows=[dict(index=3,generation=7,offset=n*4096,length=4096) for n in range(11)]
        with patch('native_memory.PREFAULT_LIMIT',4):value=prefault(self.guest(wire),rows)
        self.assertEqual(wire.rows,[(3,7,n*4096,4096) for n in range(11)])
        self.assertEqual(value['bytes'],11*4096)
        self.assertEqual(value['calls'],3)
        for fd in wire.fds:
            with self.assertRaises(OSError):os.fstat(fd)

    def test_validation_precedes_any_submission(self):
        for change in (dict(length=0),dict(offset=1),dict(index=-1),dict(generation=1<<64),dict(length=True)):
            wire=Wire();row=dict(index=0,generation=1,offset=0,length=4096)
            with self.assertRaises(ValueError):prefault(self.guest(wire),[row,dict(row,**change)])
            self.assertEqual(wire.commands,[])

    def test_failure_closes_both_owners(self):
        wire=Wire(fail=True)
        with self.assertRaisesRegex(RuntimeError,'injected'):
            prefault(self.guest(wire),[dict(index=0,generation=1,offset=0,length=4096)])
        self.assertEqual(wire.commands,['getfd','x-idax-prefault-data','closefd'])
        with self.assertRaises(OSError):os.fstat(wire.fds[0])

    def test_checkpoint_source_only_keeps_sealed_coordinates_without_group_state(self):
        wire=Wire();execute=wire.execute;arguments=[]
        def capture(command,args=None,fd=None):
            if command=='x-idax-prefault-data':arguments.append(args.copy())
            return execute(command,args,fd)
        wire.execute=capture
        rows=[dict(index=3,generation=7,offset=8192,length=4096)]
        value=prefault(self.guest(wire),rows,source_only=True)
        self.assertEqual(wire.rows,[(3,7,8192,4096)])
        self.assertEqual(value['bytes'],4096)
        self.assertTrue(arguments[0]['source-only'])
        self.assertNotIn('source-fdname',arguments[0])
        with self.assertRaises(OSError):os.fstat(wire.fds[0])

    def test_source_only_rejects_unsealed_legacy_transport(self):
        wire=Wire();guest=self.guest(wire);guest.prefault_fd=False
        with self.assertRaisesRegex(ValueError,'sealed range transport'):
            prefault(guest,[dict(index=0,generation=1,offset=0,length=4096)],source_only=True)
        self.assertEqual(wire.commands,[])

    def test_empty_has_no_work(self):
        wire=Wire();self.assertEqual(prefault(self.guest(wire),[]),{})
        self.assertEqual(wire.commands,[])

    def test_partial_success_is_not_ready_and_releases_local_fd(self):
        wire=Wire()
        execute=wire.execute
        def incomplete(command, args=None, fd=None):
            value=execute(command,args,fd)
            if command=='x-idax-prefault-data':value['bytes']-=4096
            return value
        wire.execute=incomplete
        with self.assertRaisesRegex(RuntimeError,'incomplete'):
            prefault(self.guest(wire),[dict(index=0,generation=1,offset=0,length=8192)])
        with self.assertRaises(OSError):os.fstat(wire.fds[0])


if __name__=='__main__':unittest.main()
