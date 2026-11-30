"""Restore ordering and range authorization across frozen VM snapshots."""
import sys
from pathlib import Path
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'linux/qemu'))
from native_memory import merge_ranges, restore_memory

class QMP:
    def __init__(self, status='paused', fail=False):
        self.calls=[]
        self.status=status
        self.fail=fail
    def execute(self, command, args=None):
        self.calls.append(command)
        if command=='query-status': return {'status':self.status}
        if command=='x-idax-prefault' and self.fail: raise RuntimeError('prefault failed')
        return {}

class NativeMemoryTests(unittest.TestCase):
    def record(self):
        return dict(bindings=[],ram='/tmp/snapshot.state',hot_ranges=[
            dict(index=1,generation=3,offset=4096,length=8192)])
    def guest(self,qmp):
        return type('Guest',(),{'memory_transport':'exec','vm':type('VM',(),{'qmp':qmp})()})()
    def test_ranges_merge_only_with_identical_generation_and_no_gap(self):
        rows=[dict(index=1,generation=3,offset=4096,length=8192),
            dict(index=1,generation=3,offset=8192,length=8192),
            dict(index=1,generation=4,offset=8192,length=8192),
            dict(index=2,generation=3,offset=8192,length=8192)]
        merged=merge_ranges(rows)
        self.assertEqual(len(merged),3)
        self.assertEqual(merged[0]['length'],12288)
    @patch('native_memory.wait_migration',return_value={})
    def test_restore_prepares_before_resuming(self, wait):
        qmp=QMP()
        result=restore_memory(self.guest(qmp),self.record())
        self.assertEqual(qmp.calls,['stop','migrate-incoming','query-status','x-idax-prefault','cont'])
        self.assertEqual(result['paused_state'],'paused')
    @patch('native_memory.wait_migration',return_value={})
    def test_restore_invalidates_cached_host_policy_after_incoming(self, wait):
        qmp=QMP();guest=self.guest(qmp);guest.call=lambda command:qmp.calls.append(command) or {'epoch':1}
        record=self.record();record['source_policy']=dict(enabled=True,ranges=[])
        value=restore_memory(guest,record)
        self.assertEqual(qmp.calls[-2:],['cont','catalog-policy-reset'])
        self.assertEqual(value['policy_reset'],{'epoch':1})

    @patch('native_memory.wait_migration',return_value={})
    def test_failure_keeps_vm_paused(self, wait):
        qmp=QMP(fail=True)
        with self.assertRaisesRegex(RuntimeError,'prefault failed'):
            restore_memory(self.guest(qmp),self.record())
        self.assertNotIn('cont',qmp.calls)
    @patch('native_memory.wait_migration',return_value={})
    def test_restore_requires_paused_state(self, wait):
        for status in ('running','shutdown','internal-error'):
            with self.subTest(status=status):
                qmp=QMP(status=status)
                with self.assertRaisesRegex(RuntimeError,'not paused'):
                    restore_memory(self.guest(qmp),self.record())
                self.assertNotIn('x-idax-prefault',qmp.calls)
                self.assertNotIn('cont',qmp.calls)
