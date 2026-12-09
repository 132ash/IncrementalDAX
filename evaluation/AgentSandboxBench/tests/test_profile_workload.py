import json
from pathlib import Path
import sys
import tempfile
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from incremental_workloads import reread_evidence
from profile_workload import profile_result,require_profile
from workload_registry import load_registry,validate_step_output


class ProfileTests(unittest.TestCase):
    def test_count_only_read_bytes_of_runtime_created_files(self):
        rows=['10 read(3</work/model>, ""..., 4096) = 1024',
              '11 pread64(4</work/model>, <unfinished ...>',
              '10 read(5</base/not-runtime>, "", 4096) = 300',
              '11 <... pread64 resumed>""..., 4096, 0) = 2048',
              '10 read(3</work/model>, "", 4096) = -1 EIO (error)',
              '10 mmap(NULL, 4096, PROT_READ, MAP_SHARED, 3</work/model>, 0) = 123']
        value=reread_evidence(rows,{'/work/model':4096})
        self.assertEqual(value['runtime_reread_bytes'],3072);self.assertEqual(value['reread_files'],1)
        self.assertEqual(value['incomplete_read_syscalls'],0)

    def test_admission_rejects_missing_evidence_or_changed_inputs(self):
        self.assertEqual(profile_result({'status':'PASS'})['status'],'FAIL')
        result=dict(status='PASS',memory_peak_bytes=8192,anon_peak_bytes=2048,
            observations=[dict(total_host_pfn_bytes=8192,file_cache_pfn_bytes=4096)],tools=[
                {'result':{'validation':dict(setup_complete=True,runtime_written_bytes=4096),'exit_code':0}},
                {'result':{'validation':dict(runtime_reread_bytes=8192),'exit_code':0}}])
        spec=load_registry()['hf-model-inference']
        value=dict(profile_result(result),task_id=spec['task_id'],image=spec['image'],memory_mib=spec['memory_mib'],input_digest='fixed')
        self.assertEqual(value['status'],'PASS');self.assertEqual(value['runtime_written_then_reread_bytes'],8192)
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'profile.json';path.write_text(json.dumps(value))
            require_profile(path,spec,'fixed')
            with self.assertRaises(ValueError):require_profile(path,spec,'changed')
        validate_step_output({'test_outcomes':[['18','passed']]},{'stdout':'18 passed in 0.7s'})
        with self.assertRaises(ValueError):validate_step_output({'test_outcomes':[['18','passed']]},{'stdout':'17 passed, 1 failed'})
