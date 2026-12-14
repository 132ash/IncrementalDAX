import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from export_paper_artifacts import audit_records,export,FIGURES,LIMIT,collect_records,figure_rows,aggregate_rows,flattened


def complete():
    return dict(status='PASS',source='synthetic',backend='overlaybd-ksm',workload='task',mode='mcts-beam',round=1,
                guest_kernel_release='6.19.9-idax-asb-guest',body_direct_io=True,durable_flush=True,think_time='fixed:4',
                host_total_cpu=dict(complete=True,usage_usec=1000,components_usec=dict(vmm=100,broker=200,storage=300,ksmd=400)),
                vmm_ksm_states=[dict(ksm_merge_any='yes',ksm_mergeable='yes')],
                observations=[dict(total_host_pfn_bytes=8192,file_cache_pfn_bytes=4096,idax_native_body_pfn_bytes=4096,ram_snapshot_backing_pfn_bytes=4096)],
                service_cleanup=dict(verified=True,processes=[],ublk=[],source_fds=[],unexpected_vms=[],errors=[]),
                elapsed_ns=10**9,completed_rollouts=2,timing=dict(tool_wall_ns=20,lifecycle_ns=10,accounted_ns=40),tools=[])


class ExportTests(unittest.TestCase):
    def test_export_distinguishes_unreported_residency_from_a_cold_base(self):
        row=complete()
        self.assertIsNone(flattened(row)['pre_run_native_base_resident_bytes'])
        row.update(peak_live=1,pre_run_backing_by_kind=dict(
            overlaybd=dict(page_bytes=8192,resident_bytes=8192),
            native_base=dict(page_bytes=4096,resident_bytes=0)))
        flat=flattened(row)
        self.assertEqual(flat['pre_run_overlaybd_resident_bytes'],8192)
        self.assertEqual(flat['pre_run_native_base_resident_bytes'],0)
        self.assertEqual(flat['pre_run_native_base_page_bytes'],4096)
        self.assertIsNone(flat['pre_run_other_resident_bytes'])
        self.assertEqual(flat['peak_live'],1)

    def test_unstarted_failures_are_retained_without_inventing_guest_measurements(self):
        failed=dict(status='FAIL',rollout_started=False,service_cleanup=complete()['service_cleanup'])
        report=audit_records([complete(),failed])
        self.assertEqual(report['status'],'PASS');self.assertEqual(report['unstarted_attempts'],1)
        self.assertEqual(flattened(failed)['execution_stage'],'not_started')
        self.assertEqual(audit_records([failed])['status'],'FAIL')
        failed['observations']=complete()['observations']
        self.assertEqual(audit_records([complete(),failed])['status'],'FAIL')
        failed.pop('observations');failed['service_cleanup']['ublk']=['/dev/ublkb0']
        self.assertEqual(audit_records([complete(),failed])['status'],'FAIL')

    def test_matrix_case_ids_are_scoped_and_legacy_lock_receipt_is_unchanged(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            for name in ('one','two'):
                directory=root/name/'attempt-0001';directory.mkdir(parents=True)
                result=dict(status='FAIL',error="BlockingIOError(11, 'Resource temporarily unavailable')",
                    service_cleanup=complete()['service_cleanup'])
                (directory/'request.json').write_text('{}')
                original=json.dumps(result);(directory/'result.json').write_text(original)
                (directory.parent/'matrix.json').write_text(json.dumps(dict(cases=[dict(case_id='same')],
                    attempts=[dict(attempt=1,status='FAIL',case=dict(case_id='same'),result=result)])))
            records,inventory=collect_records(root)
            self.assertEqual(inventory['observed_cases'],inventory['expected_cases'])
            self.assertTrue(all(r['rollout_started'] is False for r in records))
            self.assertEqual((directory/'result.json').read_text(),original)

    def test_terminal_sampling_policies_are_not_pooled(self):
        rows=[dict(flattened(complete()),terminal_sample_policy=p) for p in ('finish_order','completed_cold_group_before_retire')]
        values=aggregate_rows(rows)
        self.assertEqual({v['terminal_sample_policy'] for v in values},{r['terminal_sample_policy'] for r in rows})
        self.assertTrue(all(v['n']==1 for v in values))

    def test_ksm_host_switch_without_vmm_enrollment_cannot_pass(self):
        row=complete();row['vmm_ksm_states']=[]
        self.assertEqual({r['code'] for r in audit_records([row])['failures']},{'host_cpu_complete'})

    def test_density_is_counted_once_and_cdf_pools_rounds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);run=root/'density';run.mkdir();(run/'1').mkdir()
            result=complete();result.update(experiment='density',concurrency=1)
            (run/'1/result.json').write_text(json.dumps(result))
            (run/'density.json').write_text(json.dumps(dict(memory_cap_gib=4,max_oom_free_concurrency=1,
                rows=[dict(concurrency=1,result=result,marginal_pfn_mib_per_vm=None,p99_tool_latency_s=1,oom_kill=0)])))
            records,inventory=collect_records(root)
            self.assertEqual(len(records),1);self.assertEqual(inventory['expected_cases'],1)
            self.assertEqual(len(figure_rows('fig4_density_pareto',records)),1)
        rows=[]
        for values in ([1,3],[2,4]):
            record=complete();record['isolation']=dict(noisy_siblings=1,cdf=[dict(latency_s=v,probability=(i+1)/2) for i,v in enumerate(values)])
            rows.append(record)
        cdf=sorted(figure_rows('fig7_ksm_isolation',rows),key=lambda r:r['normal_tool_latency_s'])
        self.assertEqual([r['probability'] for r in cdf],[.25,.5,.75,1])

    def test_all_six_audit_failures_are_precise(self):
        good=complete();self.assertEqual(audit_records([good])['status'],'PASS')
        cases={
            'kernel_consistency':lambda r:r.update(guest_kernel_release='6.1.175'),
            'io_consistency':lambda r:r.update(body_direct_io=False),
            'host_cpu_complete':lambda r:r['host_total_cpu'].update(complete=False),
            'native_ram_split':lambda r:r['observations'][0].pop('ram_snapshot_backing_pfn_bytes'),
            'think_time_recorded':lambda r:r.update(think_time='none'),
            'cleanup_and_failures':lambda r:r['service_cleanup'].update(ublk=['/dev/ublkb12']),
        }
        for code,change in cases.items():
            bad=copy.deepcopy(good);change(bad)
            self.assertEqual({r['code'] for r in audit_records([good,bad])['failures']},{code})
        report=audit_records([good],dict(total_attempts=2,failed_attempts=1,expected_cases=2,observed_cases=1))
        self.assertEqual({r['code'] for r in report['failures']},{'cleanup_and_failures'})

    def test_eight_vectors_compact_csv_and_failed_attempt_retention(self):
        with tempfile.TemporaryDirectory() as tmp:
            output=Path(tmp)/'paper';failed=complete();failed['status']='FAIL'
            value=export([complete(),failed],output,audit=True)
            self.assertEqual(value['manifest']['failed_samples'],1)
            for name in FIGURES:
                self.assertTrue((output/(name+'.svg')).is_file());self.assertTrue((output/(name+'.pdf')).is_file())
            self.assertTrue(all(p.stat().st_size<LIMIT for p in output.iterdir()))
            self.assertIn('FAIL',(output/'measurements.csv').read_text())
