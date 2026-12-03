"""Restore ordering and range authorization across frozen VM snapshots."""
import sys
from pathlib import Path
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'linux/qemu'))
from native_memory import merge_ranges, restore_memory, validate_registration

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
    def test_registration_merges_overlap_and_adjacency_with_exact_endpoints(self):
        registration=dict(ranges=[dict(offset=8192,length=4096),dict(offset=0,length=8192),
                                  dict(offset=4096,length=4096)])
        result=validate_registration([dict(offset=0,length=12288),dict(offset=8192,length=4096)],registration)
        self.assertTrue(result['covered'])
        self.assertEqual(result['registered_bytes'],12288)
        self.assertEqual(result['merged_ranges'],1)

    def test_registration_rejects_holes_and_both_outside_endpoints(self):
        registration=dict(ranges=[dict(offset=4096,length=4096),dict(offset=12288,length=4096)])
        for offset,length in [(4096,12288),(8192,4096),(0,4096),(12288,8192)]:
            with self.subTest(offset=offset,length=length),self.assertRaises(ValueError):
                validate_registration([dict(offset=offset,length=length)],registration)

    def test_empty_registration_covers_only_empty_heat(self):
        self.assertTrue(validate_registration([],dict(ranges=[]))['covered'])
        with self.assertRaises(ValueError):
            validate_registration([dict(offset=0,length=4096)],dict(ranges=[]))

    def test_registration_matches_page_coverage_for_unsorted_fragmented_ranges(self):
        import random
        rng=random.Random(20261201)
        for _ in range(200):
            spans=[(rng.randrange(64),rng.randrange(1,9)) for _ in range(20)]
            covered={p for begin,length in spans for p in range(begin,begin+length)}
            registration=dict(ranges=[dict(offset=begin*4096,length=length*4096) for begin,length in spans])
            for _ in range(10):
                begin,length=rng.randrange(72),rng.randrange(1,12)
                hot=[dict(offset=begin*4096,length=length*4096)]
                if all(p in covered for p in range(begin,begin+length)):
                    self.assertTrue(validate_registration(hot,registration)['covered'])
                else:
                    with self.assertRaises(ValueError):validate_registration(hot,registration)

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
    def test_restore_preserves_policy_only_after_confirmed_hint_replay(self, wait):
        for replayed in (False,True):
            with self.subTest(replayed=replayed):
                qmp=QMP();execute=qmp.execute
                def checked(command,args=None):
                    result=execute(command,args)
                    return dict(**{'hints-restored':replayed,'hint-restore-ranges':17}) if command=='x-idax-query-mapping' else result
                qmp.execute=checked;guest=self.guest(qmp)
                guest.lightweight_features=dict(restore_hints=True)
                guest.call=lambda command:qmp.calls.append(command) or {'epoch':2}
                record=self.record();record['source_policy']=dict(enabled=True,ranges=[])
                result=restore_memory(guest,record)
                self.assertEqual('catalog-policy-reset' in qmp.calls,not replayed)
                self.assertEqual(result['policy_reset'],dict(restored_hints=True,ranges=17) if replayed else {'epoch':2})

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

    @patch('native_memory.wait_migration',return_value={})
    def test_shared_source_failure_is_propagated_before_mapping_and_resume(self, wait):
        from concurrent.futures import Future
        future=Future();future.set_exception(RuntimeError('shared source preparation failed'))
        qmp=QMP();guest=self.guest(qmp);guest.prefault_preparation=future
        with self.assertRaisesRegex(RuntimeError,'shared source preparation failed'):
            restore_memory(guest,self.record())
        self.assertNotIn('x-idax-prefault',qmp.calls)
        self.assertNotIn('cont',qmp.calls)
