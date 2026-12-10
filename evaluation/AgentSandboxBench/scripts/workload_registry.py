"""Pinned workload contracts, trace adapters and deterministic artifact validators."""
import argparse
import csv
import hashlib
import json
from pathlib import Path
import re
import shlex

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT/'configs/workloads'
CATEGORIES = ('swe','data-io','env-build','ml-runtime')
BRANCH_TYPES = ('divergent_sampled','same_path_fanout','setup_prefix_grpo')
REQUIRED = ('task_id','category','tier','image','memory_mib','branch_type',
            'setup_checkpoint_step','incremental_layer_profile','validator','adapter')


def validate_spec(value):
    missing = set(REQUIRED)-value.keys()
    if missing:raise ValueError('missing workload fields: '+','.join(sorted(missing)))
    if not re.fullmatch(r'[A-Za-z0-9_.-]+',value['task_id']):raise ValueError('invalid task_id')
    if value['category'] not in CATEGORIES or value['tier'] not in (1,2):raise ValueError('category/tier')
    if value['branch_type'] not in BRANCH_TYPES:raise ValueError('branch_type')
    if value['memory_mib'] not in (2048,4096,8192,32768):raise ValueError('unregistered memory tier')
    image=value['image']
    if not isinstance(image,dict) or not re.fullmatch(r'sha256:[a-f0-9]{64}',image.get('digest','')):
        raise ValueError('workload image requires a fixed digest')
    if image.get('digest_type') not in ('manifest','config'):raise ValueError('image digest type')
    if not image.get('reference'):raise ValueError('image reference')
    if type(value['setup_checkpoint_step']) is not int or value['setup_checkpoint_step']<0:
        raise ValueError('setup_checkpoint_step must be a nonnegative step count')
    if not isinstance(value['incremental_layer_profile'],list):raise ValueError('incremental layer profile')
    if not isinstance(value['validator'],dict) or not value['validator'].get('kind'):raise ValueError('validator')
    if value['adapter']['kind'] not in ('swe-trace','external-trace','incremental'):raise ValueError('adapter')
    return value


def load_registry(directory=REGISTRY):
    result={}
    for path in sorted(Path(directory).glob('*.json')):
        spec=validate_spec(json.loads(path.read_text()))
        if spec['task_id'] in result:raise ValueError('duplicate workload')
        result[spec['task_id']]=spec
    if not result:raise ValueError('empty workload registry')
    return result


def sha256(path):
    value=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(1<<20),b''):value.update(block)
    return value.hexdigest()


def test_outcomes(text):
    """Stable test counts only; elapsed time, paths and warning order are excluded."""
    return re.findall(r'\b(\d+)\s+(passed|failed|errors?|skipped|xfailed|xpassed|specs|failures|pending)\b',text)


def validate_step_output(rule, result):
    text=result.get('stdout','')+'\n'+result.get('stderr','')
    if rule.get('test_outcomes') is not None:
        if sorted(map(tuple,rule['test_outcomes']))!=sorted(test_outcomes(text)):
            raise ValueError('recorded test counts differ')
    if not all(marker in text for marker in rule.get('contains',[])):
        raise ValueError('recorded output marker missing')
    if rule.get('sha256') and hashlib.sha256(result.get('stdout','').encode()).hexdigest()!=rule['sha256']:
        raise ValueError('recorded output hash differs')


def locked_assets(manifest):
    """No implicit network access. Mirror downloads must be materialized and pinned first."""
    manifest=Path(manifest).resolve();value=json.loads(manifest.read_text());files={}
    for name,row in value['files'].items():
        if not re.fullmatch(r'[A-Za-z0-9_.-]+',name):raise ValueError('unsafe asset name')
        path=(manifest.parent/row['path']).resolve()
        if not path.is_file() or sha256(path)!=row['sha256']:raise ValueError('asset digest mismatch: '+name)
        files[name]=dict(path=str(path),sha256=row['sha256'],bytes=path.stat().st_size)
    return value,files


def validate_result(spec, result):
    rule=spec['validator'];errors=[]
    if result.get('exit_code') != rule.get('exit_code',0):errors.append('exit_code')
    kind=rule['kind']
    if kind=='fasttext':
        if not 0<result.get('model_bytes',0)<rule['max_model_bytes']:errors.append('model_bytes')
        if not rule['min_accuracy']<result.get('accuracy',-1)<=1:errors.append('accuracy')
        if result.get('evaluation_examples',0)<1:errors.append('evaluation_examples')
    elif kind=='hf-inference':
        if result.get('weights_bytes')!=rule['weights_bytes']:errors.append('weights_bytes')
        if result.get('predictions')!=rule['predictions']:errors.append('predictions')
        if result.get('weights_sha256')!=result.get('expected_weights_sha256') or not result.get('weights_sha256'):
            errors.append('weights_sha256')
    elif kind=='jvm':
        if result.get('java_major')!=17 or result.get('tests',0)<1 or result.get('failures')!=0:errors.append('jvm_tests')
    elif kind=='recorded':
        if not result.get('exit_sequence_matches') or not result.get('output_validation_passed'):errors.append('recorded_validation')
    else:raise ValueError('unknown validator kind: '+kind)
    for key,digest in rule.get('hashes',{}).items():
        if result.get('hashes',{}).get(key)!=digest:errors.append('hash:'+key)
    return dict(status='FAIL' if errors else 'PASS', errors=errors,
                scope=rule.get('scope','deterministic local functional check; no hidden verifier'))


def prepare_workload(spec, *, inputs=None, assets=None):
    """Resolve all local inputs before creating a VM; retain the sampled branch labels."""
    spec=validate_spec(spec);kind=spec['adapter']['kind']
    result=dict(spec=spec,uploads=[],branches={},steps=[],setup_checkpoint_step=spec['setup_checkpoint_step'])
    if kind=='incremental':
        if assets is None:raise ValueError('incremental tasks require a hash-locked local asset manifest')
        manifest,files=locked_assets(assets)
        required=set(spec['adapter']['assets'])
        if not required<=files.keys():raise ValueError('missing local assets: '+','.join(sorted(required-files.keys())))
        result['asset_manifest']=manifest
        result['input_digest']=sha256(assets)
        result['uploads']=[dict(source=row['path'],destination='/opt/asb-input/'+name) for name,row in files.items()]
        result['uploads'].append(dict(source=str(Path(assets).resolve()),destination='/opt/asb-input/assets.json'))
        result['uploads'].append(dict(source=str(ROOT/'scripts/incremental_workloads.py'),destination='/opt/asb-input/workload.py'))
        for stage in ('setup','run'):
            result['steps'].append(dict(id=stage,command='python3 /opt/asb-input/workload.py '+shlex.quote(spec['task_id'])+' '+stage,
                                        expected_exit_code=0,validator=spec['validator'] if stage=='run' else None))
        return result
    if inputs is None:raise ValueError('recorded workloads require a local --inputs directory')
    inputs=Path(inputs)
    if kind=='external-trace':
        from external_workload import load
        config=ROOT/spec['adapter']['config']
        cfg,replay,reference=load(config,inputs)
        directory=inputs/cfg['run']
        result['input_digest']=sha256(directory/'replay-inputs.json')
        # A replay bundle is generated by the runner from these exact saved bytes.
        result['files']=replay['files']
        environment=inputs/'guest-env.sh'
        if environment.exists():result['files']['guest-env.sh']=environment.read_text()
        result['reference']=reference
        for step,row in zip(replay['steps'],reference):
            index=step['step'];command=replay['files'][f'{index:03}.sh']
            task=spec['task_id']
            from external_five import CWD, BARRIERS
            cwd=CWD.get(task,'/testbed' if task in ('django__django-16819','matplotlib__matplotlib-24177') else '/app')
            if task=='compile-compcert' and index in BARRIERS:
                command='timeout 14400 bash -c '+shlex.quote('until test -f /probe/work/async-'+str(BARRIERS[index])+'.done; do sleep .2; done')+' || exit 95\n'+command
            command='if test -f /probe/input/guest-env.sh; then source /probe/input/guest-env.sh || exit 94; fi\n'+command
            check={}
            markers={('reshard-c4-data',33):['CONSTRAINT VIOLATIONS: NONE','FINAL VERDICT: BYTE-EXACT ROUNDTRIP ON c4_sample'],
                ('reshard-c4-data',34):['9898 files, structure + content'],
                ('large-scale-text-editing',47):['=== FULL FILE MATCHES EXPECTED ==='],
                ('large-scale-text-editing',50):['=== SOLVE.SH OUTPUT MATCHES EXPECTED ===','=== -S SCRIPT VARIANT ALSO MATCHES ==='],
                ('build-cython-ext',76):['SNIPPET OK - alexander_polynomial(-1) ='],
                ('build-cython-ext',83):['final check: numpy 2.3.0'],
                ('count-dataset-tokens',15):['science rows: 26'],('count-dataset-tokens',16):['79586']}
            if (task,index) in markers:check['contains']=markers[task,index]
            if task=='build-cython-ext' and index==82:check['test_outcomes']=[('18','passed'),('18','passed')]
            if task=='matplotlib__matplotlib-24177' and index in (88,93):check['test_outcomes']=[('60','passed')]
            if task=='mozilla__pdf.js-20957' and index in (3,5):check['contains']=['0 failures','56 pending']
            result['steps'].append(dict(id=str(index),command=command,cwd=cwd,pipefail=False,
                expected_exit_code=int(row['exit_code']),output_check=check,env=dict(OMP_NUM_THREADS='2',OPENBLAS_NUM_THREADS='2',MKL_NUM_THREADS='2',TOKENIZERS_PARALLELISM='false',GIT_CONFIG_COUNT='1',GIT_CONFIG_KEY_0='safe.directory',GIT_CONFIG_VALUE_0=cwd)))
        validation=replay.get('validation')
        if validation is None and (directory/'validation.json').exists():validation=json.loads((directory/'validation.json').read_text())
        if validation and validation.get('command'):
            result['steps'].append(dict(id='original-validator',command=validation['command'],cwd=cwd,expected_exit_code=0))
        patch=directory/'final-source.patch'
        if patch.exists():
            code="import hashlib,subprocess;print(hashlib.sha256(subprocess.check_output(['git','diff','--binary'])).hexdigest())"
            result['steps'].append(dict(id='final-patch',command='python3 -c '+shlex.quote(code),cwd=cwd,
                expected_exit_code=0,output_check={'contains':[sha256(patch)]}))
        if task=='build-cython-ext':
            from external_workload import CYTHON_VALIDATION
            result['steps'].append(dict(id='compiled-imports',command=CYTHON_VALIDATION,expected_exit_code=0))
        return result
    from prepare_prettier6604_rollouts import sampled_segment, rows_for
    cfg=json.loads((ROOT/spec['adapter']['config']).read_text())
    pins=dict(cfg.get('input_sha256',{}))
    pins.update({name:cfg[key] for name,key in [('agent-sampling.json','sampling_sha256'),
        ('rollouts.json','rollouts_sha256'),('guest-runner.sh','runner_sha256')] if key in cfg})
    pins.update({'segments/'+name+'/actions.tsv':digest for name,digest in cfg.get('manifest_sha256',{}).items()})
    for name,digest in pins.items():
        if sha256(inputs/name)!=digest:raise ValueError('frozen input digest mismatch: '+name)
    sampling=json.loads((inputs/'agent-sampling.json').read_text())
    paths=json.loads((inputs/'rollouts.json').read_text())
    if sampling['source_image'] not in (spec['image']['reference'],spec['adapter'].get('recorded_source_image')):
        raise ValueError('sampled image differs from registry')
    manifests={};normalized=[];pipeline_normalizations=[]
    for name in sorted({n for path in paths.values() for n in path}):
        with (inputs/'segments'/name/'actions.tsv').open() as stream:
            reader=csv.DictReader(stream,delimiter='\t')
            if reader.fieldnames!=['step','sha256','command']:raise ValueError('invalid trace manifest header')
            rows=list(reader)
        candidates=[s for s in sampling['segments'] if s['segment']==name]
        if not any(rows==rows_for(s) for s in candidates):raise ValueError('trace manifest differs from frozen sampling: '+name)
        manifests[name]=rows
    frozen_env=cfg.get('frozen_shell_environment',{})
    environment={k:v for k,v in frozen_env.items() if k not in ('unset','reason')}
    markers=cfg.get('key_outputs',[])
    if spec['task_id']=='pydata__xarray-6992':
        markers=[('trace_index_state',4,'__len__() should return >= 0'),('core_verify',7,'tests added'),
            ('backbone_finish',4,'fixed tests'),('backbone_finish',5,'1 failed, 3 passed'),('backbone_finish',6,'1 failed, 129 passed')]
    for role,path in paths.items():
        steps=[]
        for name in path:
            selected=sampled_segment(sampling['segments'],role,name);rows=rows_for(selected)
            # Historical Prettier inspect filenames were overwritten by later roles.
            # Reuse the existing normalization from the hash-pinned sampling log.
            if rows!=manifests[name]:normalized.append(dict(role=role,segment=name))
            for row,action in zip(rows,selected['actions']):
                check={};outcomes=test_outcomes(action.get('output',''))
                if outcomes:check['test_outcomes']=outcomes
                contains=[text for segment,index,text in markers if segment==name and index==int(row['step'])]
                if contains:check['contains']=contains
                steps.append(dict(id=selected['role']+'/'+name+'/'+row['step'],command=row['command'],cwd='/testbed',
                    expected_exit_code=action['exit_code'],output_check=check,env=environment,
                    unset_env=frozen_env.get('unset',[]),timeout=cfg['action_timeout_seconds']))
                if spec['task_id']=='pydata__xarray-6992' and name=='trace_index_state' and row['step']=='002':
                    from xarray6992_inputs import deterministic_inspection,PIPE_STDOUT_SHA
                    steps[-1].update(command=deterministic_inspection(row['command']),stdout_sha256=PIPE_STDOUT_SHA)
                    pipeline_normalizations.append(dict(role=role,step=steps[-1]['id'],
                        original_command_sha256=row['sha256'],reason='drain finite head pipelines; unchanged pipefail, exit oracle and exact stdout'))
                elif spec['task_id']=='pydata__xarray-6992' and steps[-1]['id']=='early_1/early_1_inspect/004':
                    from xarray6992_inputs import deterministic_inspection,EARLY_INSPECT_COMMAND_SHA,EARLY_INSPECT_STDOUT_SHA
                    steps[-1].update(command=deterministic_inspection(row['command'],EARLY_INSPECT_COMMAND_SHA),
                        expected_exit_code=0,stdout_sha256=EARLY_INSPECT_STDOUT_SHA)
                    pipeline_normalizations.append(dict(role=role,step=steps[-1]['id'],original_command_sha256=row['sha256'],
                        original_exit_code=action['exit_code'],expected_exit_code=0,stdout_sha256=EARLY_INSPECT_STDOUT_SHA,
                        reason='drain finite grep | head; unchanged pipefail and exact stdout'))
        result['branches'][role]=steps
    result['trace_normalization']=dict(role_specific_segments=normalized,resampled=False,source='hash-pinned agent-sampling.json')
    if pipeline_normalizations:result['trace_normalization']['pipeline_drains']=pipeline_normalizations
    result['steps']=result['branches']['backbone']
    result['setup_checkpoint_step']=sum(len(manifests[n]) for n in paths['backbone'][:spec['setup_checkpoint_step']])
    if cfg.get('final_file_sha256'):
        code="import hashlib,json;from pathlib import Path;print(json.dumps({p:hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in "+repr(list(cfg['final_file_sha256']))+"},sort_keys=True))"
        result['steps'].append(dict(id='backbone/final-source',command='python3 -c '+shlex.quote(code),cwd='/testbed',env=environment,
            unset_env=frozen_env.get('unset',[]),expected_exit_code=0,output_check={'contains':[json.dumps(cfg['final_file_sha256'],sort_keys=True)]}))
    else:
        code="import hashlib,subprocess;print(hashlib.sha256(subprocess.check_output(['git','diff','--binary'])).hexdigest())"
        result['steps'].append(dict(id='backbone/final-patch',command='python3 -c '+shlex.quote(code),cwd='/testbed',
            expected_exit_code=0,output_check={'contains':[cfg['reference_patch_sha256']]}))
    result['input_digest']=hashlib.sha256(json.dumps(dict(sampling=sha256(inputs/'agent-sampling.json'),paths=paths,
        segments={n:sha256(inputs/'segments'/n/'actions.tsv') for n in manifests}),sort_keys=True).encode()).hexdigest()
    return result


def prepare_admitted(spec, options):
    value=prepare_workload(spec,inputs=options.get('inputs'),assets=options.get('assets'))
    if spec['adapter']['kind']=='incremental':
        from profile_workload import require_profile
        if not options.get('profile'):raise ValueError('new incremental workload needs a passing profile.json: '+spec['task_id'])
        value['admission']=require_profile(options['profile'],spec,value.get('input_digest'))
    return value


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tier',type=int,choices=(1,2));args=parser.parse_args()
    print(json.dumps([v for v in load_registry().values() if args.tier is None or v['tier']==args.tier],indent=2))


if __name__=='__main__':main()
