import copy
import csv
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import subprocess
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from workload_registry import load_registry,validate_spec,validate_result,locked_assets,prepare_workload


class RegistryTests(unittest.TestCase):
    def test_finite_head_drain_preserves_output_and_producer_failures(self):
        from xarray6992_inputs import DRAIN_HEAD,deterministic_inspection
        for code in (0,7):
            producer=f"python3 -c 'import sys;sys.stdout.write(\"x\"*200000);sys.stdout.flush();sys.exit({code})'"
            run=subprocess.run(['bash','-o','pipefail','-c',DRAIN_HEAD+producer+' | head -c 1'],capture_output=True,timeout=10)
            self.assertEqual(run.stdout,b'x');self.assertEqual(run.returncode,code,run.stderr)
        with self.assertRaises(ValueError):deterministic_inspection('unrecognized command')

    def test_xarray_early_inspect_drain_locks_command_output_and_exit(self):
        from xarray6992_inputs import DRAIN_HEAD
        from rollout_engine import RolloutEngine
        inputs=Path(__file__).resolve().parents[3]/'moti/experiments/exp3-RL-fork/workloads/xarray-6992-rl-fork'
        prepared=prepare_workload(load_registry()['pydata__xarray-6992'],inputs=inputs)
        step,=[s for s in prepared['branches']['early_1'] if s['id']=='early_1/early_1_inspect/004']
        self.assertEqual(step['command'],DRAIN_HEAD+'cd /testbed && grep -n "reset_index" -A 60 xarray/core/dataarray.py | head -80')
        self.assertEqual(step['expected_exit_code'],0)
        self.assertEqual(step['stdout_sha256'],'819f69e2b65ff043ce9ccfe0bbeaa66485f4ec8faf1f77e509a0acd678605ecf')
        rec,=[x for x in prepared['trace_normalization']['pipeline_drains'] if x['step']==step['id']]
        self.assertEqual((rec['original_exit_code'],rec['expected_exit_code']),(141,0))
        with self.assertRaisesRegex(RuntimeError,'^tool stdout digest mismatch$'):RolloutEngine.validate_tool(step,dict(exit_code=0,stdout='wrong',stderr=''))

    def test_frozen_role_specific_inspect_actions_and_input_integrity(self):
        from prepare_prettier6604_rollouts import rows_for
        spec=load_registry()['prettier__prettier-6604']
        def segment(role,name,command):
            return dict(role=role,segment=name,actions=[dict(command=command,exit_code=0,output='1 passed')])
        samples=[segment('backbone','setup','printf setup'),segment('backbone','finish','printf finish'),
            segment('left','inspect','printf left\nprintf done'),segment('right','inspect','printf right')]
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);inputs=root/'trace';inputs.mkdir()
            (inputs/'agent-sampling.json').write_text(json.dumps(dict(source_image=spec['image']['reference'],segments=samples)))
            (inputs/'rollouts.json').write_text(json.dumps(dict(backbone=['setup','finish'],left=['setup','inspect'],right=['setup','inspect'])))
            for sample in samples:
                directory=inputs/'segments'/sample['segment'];directory.mkdir(parents=True,exist_ok=True)
                with (directory/'actions.tsv').open('w') as stream:
                    writer=csv.DictWriter(stream,fieldnames=['step','sha256','command'],delimiter='\t',lineterminator='\n')
                    writer.writeheader();writer.writerows(rows_for(sample))
            config=root/spec['adapter']['config'];config.parent.mkdir()
            config.write_text(json.dumps(dict(sampling_sha256=hashlib.sha256((inputs/'agent-sampling.json').read_bytes()).hexdigest(),
                rollouts_sha256=hashlib.sha256((inputs/'rollouts.json').read_bytes()).hexdigest(),action_timeout_seconds=60,
                frozen_shell_environment=dict(PATH='/fixed/bin',unset=['CONDA_PREFIX']),reference_patch_sha256='a'*64)))
            with patch('workload_registry.ROOT',root):
                prepared=prepare_workload(spec,inputs=inputs)
                self.assertEqual(prepared['branches']['left'][1]['command'],rows_for(samples[2])[0]['command'])
                self.assertEqual(prepared['branches']['right'][1]['command'],'printf right')
                self.assertEqual(prepared['trace_normalization']['role_specific_segments'],[dict(role='left',segment='inspect')])
                self.assertEqual(prepared['steps'][0]['env'],dict(PATH='/fixed/bin'))
                self.assertEqual(prepared['steps'][0]['unset_env'],['CONDA_PREFIX'])
                (inputs/'segments/inspect/actions.tsv').write_text('step\tsha256\tcommand\n001\t'+hashlib.sha256(b'printf tampered').hexdigest()+'\tprintf tampered\n')
                with self.assertRaisesRegex(ValueError,'differs from frozen sampling'):prepare_workload(spec,inputs=inputs)
                (inputs/'agent-sampling.json').write_text('{}')
                with self.assertRaisesRegex(ValueError,'frozen input digest'):prepare_workload(spec,inputs=inputs)

    def test_registry_covers_existing_and_incremental_tasks(self):
        values=load_registry()
        self.assertEqual(len(values),14)
        self.assertEqual(sum(s['tier']==1 for s in values.values()),8)
        self.assertTrue({2048,4096,8192}<={s['memory_mib'] for s in values.values()})
        self.assertEqual(values['large-scale-text-editing']['branch_type'],'same_path_fanout')
        for task in ('apache__logging-log4j2','hf-model-inference','train-fasttext'):
            self.assertEqual(values[task]['branch_type'],'setup_prefix_grpo')
            with self.assertRaises(ValueError):prepare_workload(values[task])
        bad=copy.deepcopy(values['train-fasttext']);bad['image']['digest']='latest'
        with self.assertRaises(ValueError):validate_spec(bad)

    def test_validators_use_outputs_not_only_exit_code(self):
        registry=load_registry();spec=registry['train-fasttext']
        good=dict(exit_code=0,model_bytes=100000,accuracy=.7,evaluation_examples=20)
        self.assertEqual(validate_result(spec,good)['status'],'PASS')
        for bad in (dict(good,accuracy=.62),dict(good,model_bytes=150*1024*1024),dict(good,evaluation_examples=0)):
            self.assertEqual(validate_result(spec,bad)['status'],'FAIL')
        self.assertEqual(validate_result(registry['apache__logging-log4j2'],dict(exit_code=0,java_major=17,tests=12,failures=0))['status'],'PASS')
        hf=dict(exit_code=0,weights_bytes=267832558,predictions=['POSITIVE','NEGATIVE'],weights_sha256='a',expected_weights_sha256='a')
        self.assertEqual(validate_result(registry['hf-model-inference'],hf)['status'],'PASS')
        self.assertEqual(validate_result(registry['hf-model-inference'],dict(hf,predictions=['NEGATIVE','NEGATIVE']))['status'],'FAIL')

    def test_asset_locks_are_verified_before_guest_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/'asset').write_bytes(b'pinned')
            path=root/'assets.json';path.write_text(json.dumps(dict(files={'model.tar':dict(path='asset',sha256=hashlib.sha256(b'pinned').hexdigest())})))
            self.assertEqual(locked_assets(path)[1]['model.tar']['bytes'],6)
            (root/'asset').write_bytes(b'changed')
            with self.assertRaises(ValueError):locked_assets(path)
