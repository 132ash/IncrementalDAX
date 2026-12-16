"""CSV shape checks. No VM or service access."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from evaluation.shale.analysis.tools.compare import MODES, summarize, cross_check, render, check_archives


def fixture():
    metrics, cuts = [], []
    for i, mode in enumerate(MODES):
        metrics.append(dict(scenario='example', mode=mode, events_sha256='frozen', run_id=mode,
                            verified='4', passed='3', peak_live='4', peak_gib=str(4+i), elapsed_s='100',
                            gib_s='420', read_bytes=str(2**30*(1+i)), write_bytes=str(2**30),
                            io_bytes=str(2**30*(2+i)), starts='1', tools='10', saves='2', restores='4',
                            selection_sha256='choice', shared_feedback_sha256='feedback',
                            rewards='{}', verifiers='{}'))
        for k in range(4):
            cuts.append(dict(scenario='example', mode=mode, run_id=mode, checkpoint=str(k//2),
                             fork_event=f'f{k}', branch=str(k), first_tool='e43' if k else '',
                             restore_ns='50000000', restore_to_first_tool_ns='80000000' if k else '',
                             owner='p', snapshot_id=f's{k//2}', writer_event='e9', writer_ns='2000000000',
                             save_ns='500000000', hold_ns='100000000', exit_ns='30000000',
                             freeze_ns='50000' if i == 0 else '', seal_root_ns='', handoff_ns='',
                             freeze_write_bytes='', precopy_ms='230' if i else '',
                             remaining_ms='55' if i else '', index_ns='900000' if i else ''))
    return metrics, cuts


class Summary(unittest.TestCase):
    def test_per_event_units(self):
        rows, paired = summarize(*fixture())
        self.assertEqual(len(paired), 2)
        self.assertEqual(rows[0]['writer_s'], 2)
        self.assertEqual(rows[0]['save_s'], 1)
        self.assertEqual(rows[0]['hold_s'], .2)
        self.assertEqual(rows[0]['first_tools'], 3)
        self.assertEqual(rows[0]['restore_to_first_tool_median_ms'], 80)
        self.assertEqual(rows[1]['precopy_s'], .46)
        self.assertEqual(rows[1]['exit_s'], .06)
        self.assertEqual(paired[0]['read_gib_fraction'], .5)
        self.assertIn('50.0%', render(rows, paired, []))
        published = [{k.replace('io_gib', 'io_bytes'):str(v*2**30 if k == 'io_gib_saved' else v)
                      for k,v in p.items()} for p in paired]
        cross_check(paired, published)
        published[0]['io_bytes_saved'] = '1'
        with self.assertRaises(ValueError):
            cross_check(paired, published)

    def test_missing_writer_and_incomplete_group(self):
        metrics, cuts = fixture()
        for row in cuts:
            row.update(writer_event='', writer_ns='')
        rows, pairs = summarize(metrics, cuts)
        self.assertIsNone(rows[0]['writer_s'])
        self.assertIsNone(pairs[0]['writer_s_fraction'])
        rows, pairs = summarize(metrics[:2], cuts[:8])
        self.assertEqual(len(rows), 2)
        self.assertEqual(pairs, [])

    def test_refuse_mismatched_observations(self):
        for change in [dict(fork_event='f1'), dict(save_ns='1'), dict(first_tool='e77',
                                                               restore_to_first_tool_ns='50000000')]:
            metrics, cuts = fixture()
            cuts[-4].update(**change)
            with self.assertRaises(ValueError):
                summarize(metrics, cuts)

    def test_retained_cut_and_removed_runtime(self):
        rows, _ = summarize(*fixture())
        attempts = [dict(scenario='example', mode='idax', path='idax/example/attempt-001', status='PASS')]
        runtime = '/test/runtime/idax-full/123'
        raw = {'protocol.json':dict(plan_sha256='id', target=dict(runtime_root='/test/runtime')),
               'inputs.json':dict(plan_sha256='id'), 'status.json':dict(status='PASS'),
               'result.json':dict(run_id='idax', status='PASS', events_sha256='frozen',
                                  memory_peak_bytes=4*2**30, memory_gib_seconds=420,
                                  elapsed_ns=100*10**9, io_delta=dict(rbytes=2**30, wbytes=2**30),
                                  runtime=runtime, service_cleanup=dict(verified=True), rollout_start_monotonic_ns=2),
               'pre-run-backing-residency.json':dict(status='PASS', resident_bytes=0,
                                                     files=[dict(resident_bytes=0, checked_ns=1)]),
               'idax-cuts.json':dict(run_id='idax', runtime=runtime,
                                     cuts=[dict(physical_restores=2, zero_record_pages=1, payload_pages=3)]*2)}
        with patch.object(Path, 'read_bytes', lambda p:json.dumps(raw[p.name]).encode()), \
             patch.object(Path, 'stat') as st, patch.object(Path, 'lstat') as lst:
            st.return_value.st_size = 1
            with self.assertRaisesRegex(ValueError, 'unreleased'):
                check_archives(Path('/raw'), attempts, rows[:1])
            lst.side_effect = FileNotFoundError
            self.assertEqual(check_archives(Path('/raw'), attempts, rows[:1])[0]['idax_zero_record_pages'], 2)


if __name__ == '__main__':
    unittest.main()
