"""Configuration dispatch to the existing prepared-host task controllers."""
import json
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
TASKS = {'prettier__prettier-6604': 'prettier6604',
         'sphinx-doc__sphinx-7590': 'sphinx7590', 'pydata__xarray-6992': 'xarray6992'}
FIELDS = {'replay_policy', 'inputs', 'output_root', 'cache_backup_directory', 'backend', 'checkpoint_after_step', 'task_id', 'version', 'host_shared_files', 'light_merge_boundary_meminfo', 'host_file_monitor', 'damon_observe', 'host_current_only', 'frozen_export', 'reference', 'damon_disable', 'monitor_mode', 'task_endpoint_metrics', 'light_monitor', 'host_prefix_count', 'light_skip_boundary_vmstat', 'rollout', 'grpo_create_before_setup'}


def read(path):
    return json.loads(Path(path).read_text())


def write(path, value):
    with Path(path).open('x') as stream:
        json.dump(value, stream, indent=2); stream.write('\n')


def configuration(path, backend=None, boundary=None, storage=None):
    cfg = read(path)
    required = FIELDS - {'light_merge_boundary_meminfo', 'light_skip_boundary_vmstat', 'grpo_create_before_setup', 'cache_backup_directory', 'frozen_export', 'replay_policy', 'physical_cache_after_segments', 'shared_cache_measurement', 'root_count', 'experiment', 'cache_mode', 'live_cache_lower', 'guest_cache_baseline', 'guest_cache_target_mib', 'light_monitor', 'monitor_mode', 'damon_observe', 'damon_disable', 'host_file_monitor', 'host_current_only', 'host_prefix_count', 'host_shared_files', 'task_endpoint_metrics'}
    if not required <= cfg.keys() or cfg.keys() - FIELDS or cfg['version'] != 2:
        raise ValueError('unsupported task workflow config fields/version')
    if cfg['task_id'] not in TASKS or cfg['backend'] != 'agentenv' or backend not in (None, 'agentenv'):
        raise ValueError('these task adapters support AgentENV only')
    if storage not in (None, 'isolated'):
        raise ValueError('these task adapters use isolated storage')
    if boundary is not None:
        cfg['checkpoint_after_step'] = int(boundary)
    boundary = cfg['checkpoint_after_step']
    if isinstance(boundary, bool) or boundary is not None and not isinstance(boundary, int):
        raise ValueError('checkpoint step must be an integer or null')
    profile = TASKS[cfg['task_id']]
    allowed = {'prettier6604': 24, 'sphinx7590': 29, 'xarray6992': 22}
    if boundary is not None and boundary != allowed[profile]:
        raise ValueError('supported checkpoint step: '+str(allowed[profile]))
    if cfg['rollout'] not in ('single', 'grpo', 'bpo', 'tvcache'):
        raise ValueError('unsupported rollout')
    if cfg['rollout'] != 'single' and (profile != 'prettier6604' or boundary is not None or not cfg.get('frozen_export')):
        raise ValueError('branch schedules require the corrected Prettier export; boundaries belong to the schedule')
    policy = cfg.get('replay_policy', 'strict')
    allowed_policies = ('strict', 'sphinx-pipeline-v2') if profile == 'sphinx7590' else ('xarray-approved-sigpipe',) if profile == 'xarray6992' else ('strict',)
    if policy not in allowed_policies or boundary is not None and policy == 'sphinx-pipeline-v2':
        raise ValueError('unsupported replay policy for this task/mode')
    cfg['replay_policy'] = policy
    for key in ('inputs', 'reference', 'output_root', 'cache_backup_directory', 'frozen_export'):
        if cfg.get(key): cfg[key] = str((ROOT / cfg[key]).resolve())
    simple = cfg['rollout']=='single' and boundary is None
    mode = cfg.get('monitor_mode', 'continuous')
    grpo_off=profile=='prettier6604' and cfg['rollout']=='grpo' and boundary is None and not (
        cfg.get('host_file_monitor') or cfg.get('host_shared_files') or cfg.get('host_prefix_count'))
    from host_persistent_input import local_grpo_config
    current_grpo=local_grpo_config(cfg)
    if mode not in ('continuous', 'off') or mode=='off' and not (simple or grpo_off or current_grpo):
        raise ValueError('monitor_mode off requires a complete single task or ordinary seven-guest GRPO without extra measurement')
    cfg['light_monitor'] = cfg.get('light_monitor', simple and mode!='off')
    light_rollout = profile=='prettier6604' and cfg['rollout'] in ('grpo','bpo') and boundary is None
    if type(cfg['light_monitor']) is not bool or cfg['light_monitor'] and not (simple or light_rollout):
        raise ValueError('light_monitor requires an ordinary single task or Prettier GRPO/BPO without physical analysis')
    if mode=='off' and cfg['light_monitor']:
        raise ValueError('monitor_mode off cannot enable light_monitor')
    if 'grpo_create_before_setup' in cfg:
        if type(cfg['grpo_create_before_setup']) is not bool or cfg['grpo_create_before_setup'] and not (
                grpo_off and (mode=='off' or cfg['light_monitor']) and not (cfg.get('damon_observe') or cfg.get('damon_disable'))):
            raise ValueError('grpo_create_before_setup requires ordinary seven-guest light GRPO or monitor-off')
    if 'light_skip_boundary_vmstat' in cfg:
        if type(cfg['light_skip_boundary_vmstat']) is not bool or cfg['light_skip_boundary_vmstat'] and not (
                (cfg.get('grpo_create_before_setup') or current_grpo) and cfg['light_monitor'] and mode=='continuous'):
            raise ValueError('light_skip_boundary_vmstat requires sampled create-before-setup GRPO or local current GRPO')
    if 'light_merge_boundary_meminfo' in cfg:
        if type(cfg['light_merge_boundary_meminfo']) is not bool or cfg['light_merge_boundary_meminfo'] and not (
                current_grpo and cfg.get('light_skip_boundary_vmstat') and cfg['light_monitor'] and mode=='continuous'):
            raise ValueError('light_merge_boundary_meminfo requires local current GRPO with boundary vmstat skipped')
    if 'damon_observe' in cfg and (type(cfg['damon_observe']) is not bool or cfg['damon_observe'] and not (profile=='prettier6604' and cfg['light_monitor'])):
        raise ValueError('damon_observe requires a complete light Prettier task')
    if 'damon_disable' in cfg and (type(cfg['damon_disable']) is not bool or cfg['damon_disable'] and not cfg.get('damon_observe')):
        raise ValueError('damon_disable requires complete light Prettier DAMON observation')
    if 'host_file_monitor' in cfg and (type(cfg['host_file_monitor']) is not bool or cfg['host_file_monitor'] and
            (boundary is not None or cfg['rollout'] not in ('single','grpo','bpo') or cfg['rollout']=='bpo' and not cfg['light_monitor'])):
        raise ValueError('host_file_monitor supports ordinary tasks, GRPO or explicit light BPO without fine physical analysis')
    if 'host_current_only' in cfg and (type(cfg['host_current_only']) is not bool or cfg['host_current_only'] and not (
            (simple or current_grpo) and (cfg['light_monitor'] and mode=='continuous' or not cfg['light_monitor'] and mode=='off') and cfg.get('host_file_monitor') and
            not (cfg.get('damon_observe') or cfg.get('damon_disable')))):
        raise ValueError('host_current_only requires a complete light/monitor-off task or explicit local Prettier GRPO, with default reclaim')
    if 'task_endpoint_metrics' in cfg and (type(cfg['task_endpoint_metrics']) is not bool or cfg['task_endpoint_metrics'] and not (
            profile in ('sphinx7590','xarray6992') and simple and mode=='continuous' and cfg['light_monitor'] and cfg.get('host_current_only') and cfg.get('host_file_monitor'))):
        raise ValueError('task_endpoint_metrics requires one complete light Python current-only task')
    if 'host_prefix_count' in cfg:
        if type(cfg['host_prefix_count']) is not int or cfg['host_prefix_count'] not in (1,7) or not (light_rollout and cfg['rollout']=='grpo' and cfg['light_monitor'] and cfg.get('host_file_monitor')):
            raise ValueError('host_prefix_count requires 1 or 7 ordinary light GRPO guests with host sampling')
    if 'host_shared_files' in cfg:
        if type(cfg['host_shared_files']) is not bool or cfg['host_shared_files'] and not (light_rollout and cfg['light_monitor'] and cfg.get('host_file_monitor') and not (cfg.get('host_prefix_count') or cfg.get('damon_observe') or cfg.get('damon_disable'))):
            raise ValueError('host_shared_files requires complete light host GRPO/BPO with default reclaim')
    output = Path(cfg['output_root'])
    if output == ROOT/'.artifacts' or not output.is_relative_to(ROOT/'.artifacts'):
        raise ValueError('output_root must be inside project .artifacts')
    if profile != 'prettier6604' and not cfg.get('cache_backup_directory'):
        raise ValueError('Python tasks require their verified cache backup directory')
    return cfg


def commands(cfg, cache, tool_capture=False, durable_phase=None, bundle=None, agent_config=None, task_config=None, replay_source=None, physical_after=None, persistent_input=False):
    """Return the existing input checker and isolated runtime commands."""
    if any((tool_capture, durable_phase, bundle, agent_config, task_config, replay_source, physical_after,)):
        raise ValueError('only frozen workload replay is supported by the consolidated platform')
    profile = TASKS[cfg['task_id']]
    check = [sys.executable, '-B']
    live = ['bash', str(ROOT/'scripts/validate-isolated-storage.sh'), '--automatic-window', '--immutable-cache-seed', str(cache)]
    if persistent_input:
        from host_persistent_input import single_config
        single_config(cfg,local_no_proxy=os.environ.get('ASB_LOCAL_NO_PROXY')=='on')
        live[live.index('--immutable-cache-seed')]='--persistent-cache-seed'
    if profile == 'prettier6604':
        check += [str(ROOT/'scripts/run_prettier6604.py'), '--official-task', cfg['inputs'], '--expected-official-audit', cfg['reference']]
        live += ['--prettier6604-task', cfg['inputs'], '--expected-official-audit', cfg['reference']]
        if cfg['rollout'] != 'single':
            check[2] = str(ROOT/'scripts/run_prettier6604_grpo.py')
            common = ['--frozen-export', cfg['frozen_export'], '--schedule', cfg['rollout']]
            check += common
            live += ['--prettier6604-export', cfg['frozen_export'], '--prettier6604-schedule', cfg['rollout']]
            if cfg['rollout'] == 'grpo': live += ['--prettier6604-grpo-capacity-gib', '16']
        elif cfg['checkpoint_after_step']:
            check += ['--checkpoint']; live += ['--prettier6604-checkpoint']
        else:
            live += ['--prettier6604-readonly-replay']
    else:
        check += [str(ROOT/'scripts/run_xarray6992.py'), '--inputs', cfg['inputs'], '--task-profile', profile, '--persistent-sampling']
        live += ['--python-task-profile', profile, '--python-backbone-inputs', cfg['inputs'], '--python-readonly-replay', '--python-persistent-sampling']
        if cfg['replay_policy'] == 'xarray-approved-sigpipe':
            check += ['--diagnostic-continuation']; live += ['--python-diagnostic-continuation']
        if cfg['replay_policy'] == 'sphinx-pipeline-v2':
            check += ['--sphinx-pipeline-diagnostic', '--sphinx-pipeline-policy-version', '2']
            live += ['--python-sphinx-pipeline-diagnostic', '--python-sphinx-pipeline-policy-version', '2']
        if cfg['checkpoint_after_step']:
            check += ['--checkpoint', '--expected-evaluation-raw', cfg['reference']]
            live += ['--python-checkpoint', '--python-expected-evaluation-raw', cfg['reference']]
    if cfg.get('light_monitor'):
        check += ['--light-monitor']; live += ['--light-monitor']
    if cfg.get('damon_observe'):
        check += ['--damon-observe']; live += ['--damon-observe']
    if cfg.get('damon_disable'):
        check += ['--damon-disable']; live += ['--damon-disable']
    if cfg.get('host_file_monitor'):
        live += ['--host-file-monitor']
    if cfg.get('host_current_only'):
        live += ['--host-current-only']
    if cfg.get('task_endpoint_metrics'):
        check += ['--endpoint-metrics']; live += ['--task-endpoint-metrics']
    if cfg.get('host_shared_files'):
        check += ['--host-shared-files']; live += ['--host-shared-files']
    if cfg.get('host_prefix_count'):
        check += ['--host-prefix-count',str(cfg['host_prefix_count'])]
        live += ['--host-prefix-count',str(cfg['host_prefix_count'])]
    if cfg.get('monitor_mode')=='off':
        check += ['--monitor-mode','off']
        live += ['--prettier6604-monitor-mode' if profile=='prettier6604' else '--python-monitor-mode','off']
    if cfg.get('grpo_create_before_setup'):
        check += ['--grpo-create-before-setup']
        live += ['--prettier6604-grpo-create-before-setup']
    if cfg.get('light_skip_boundary_vmstat'):
        check += ['--light-skip-boundary-vmstat'];live += ['--light-skip-boundary-vmstat']
    if cfg.get('light_merge_boundary_meminfo'):
        check += ['--light-merge-boundary-meminfo'];live += ['--light-merge-boundary-meminfo']
    return check + ['--check-only'], live


def preflight(cfg, offline=False, tool_capture=False, durable_phase=None, bundle=None, agent_config=None, task_config=None, replay_source=None, physical_after=None):
    if any((tool_capture, durable_phase, bundle, agent_config, task_config, replay_source, physical_after,)):
        raise ValueError('only frozen workload replay is supported by the consolidated platform')
    check, _ = commands(cfg, ROOT/'.artifacts/not-created-cache',tool_capture,durable_phase,bundle,agent_config,task_config,replay_source,physical_after)
    verified = subprocess.run(check, cwd=ROOT, capture_output=True, text=True, timeout=60)
    if verified.returncode:
        raise ValueError('frozen input validation failed: '+verified.stderr[-2000:])
    state = dict(status='VALIDATED', scope='offline frozen inputs', input_check=verified.stdout.strip(), effective_config=cfg)
    if offline: return state
    from isolated_storage import available, capacity_budget, GIB
    capacity = 32 if cfg['rollout'] in ('bpo', 'tvcache') else 16 if cfg['rollout'] == 'grpo' else 24 if cfg['task_id'] == 'prettier__prettier-6604' and cfg['checkpoint_after_step'] else 16 if cfg['checkpoint_after_step'] else 8
    archive_reserve=0
    budget = capacity_budget(available(ROOT)-archive_reserve, capacity*GIB)
    budget['checkpoint_archive_reserved_bytes']=archive_reserve
    budget['actual_host_available_bytes']=available(ROOT)
    if os.geteuid() != 0: raise RuntimeError('root required for prepared-host live runs')
    if not budget['ready']: raise RuntimeError('insufficient disk budget: '+json.dumps(budget))
    from validate_isolated_agentenv import SERVICE, IMAGE
    service = read_json_command(['docker', 'inspect', SERVICE])[0]
    if not service['State']['Running'] or service['Image'] != IMAGE:
        raise RuntimeError('prepared source service/image unavailable; existing service untouched')
    state.update(status='READY', scope='prepared-host inputs and storage budget', storage=budget,
                 source_service_name=SERVICE,
                 restore_semantics='complete VM state' if durable_phase or cfg['checkpoint_after_step'] or cfg['rollout'] in ('bpo', 'tvcache') else 'not exercised')
    return state


def read_json_command(argv):
    return json.loads(subprocess.check_output(argv, timeout=25))


def report(directory, output):
    receipt = read(directory/'result.json')
    if receipt['status'] != 'PASS': raise ValueError('workflow is failed/incomplete')
    cfg = read(directory/'effective-config.json'); child = Path(receipt['storage_result_dir'])
    outer = read(child/'result.json')
    required_cleanup=('owned_container_removed', 'mount_and_loop_removed', 'successful_fixture_removed', 'original_firecracker_identities_unchanged', 'original_service_unchanged')
    if receipt.get('online_agent') or 'original_source_firecracker_identities_unchanged' in outer['cleanup']:
        required_cleanup=tuple('original_source_firecracker_identities_unchanged' if k=='original_firecracker_identities_unchanged' else k for k in required_cleanup)
    if outer['status'] != 'PASS' or not all(outer['cleanup'].get(k) for k in required_cleanup):
        raise ValueError('owned runtime or cleanup incomplete')
    if receipt.get('local_no_proxy_check'):
        check=outer['local_no_proxy_check']
        if check['status']!='PASS' or check['actions']!=0:raise ValueError('short local check incomplete')
        output.mkdir(parents=True,exist_ok=False)
        write(output/'summary.json',dict(check,cleanup=outer['cleanup'],scope='One local creation and proxy/network checks; no benchmark actions or guest sampling'))
        write(output/'result.json',dict(status='PASS',cleanup=outer['cleanup'],scope='Local-no-proxy short check only'))
        return output
    raw = child/('prettier6604' if cfg['task_id'] == 'prettier__prettier-6604' else 'python-backbone')
    if cfg.get('task_endpoint_metrics'):
        from external_task_metrics import validate_result
        validate_result(read(raw/'result.json'))
    if output.exists() or output.is_relative_to(directory) or output.is_relative_to(child) or not output.is_relative_to(ROOT/'.artifacts'):
        raise ValueError('report output must be new, separate, inside .artifacts')
    if receipt.get('workflow')=='tool-capture-demo':
        raise ValueError('legacy tool-capture reports require the pre-consolidation archive')
    elif cfg.get('monitor_mode')=='off':
        from report_task_overview import write_tool_report
        output.mkdir(parents=True, exist_ok=False)
        write(output/'summary.json', write_tool_report(raw, output))
    elif (raw/'runtime-monitor.json').exists() and read(raw/'runtime-monitor.json').get('profile')=='light':
        from report_task_overview import write_report as light_report
        output.mkdir(parents=True, exist_ok=False)
        write(output/'summary.json', light_report(raw, output))
    elif cfg['task_id'] == 'prettier__prettier-6604':
        if cfg['rollout'] != 'single':
            from report_prettier6604_grpo import report as schedule_report
            summary = schedule_report(raw, output, Path(cfg['inputs']))
        else:
            if cfg['checkpoint_after_step']:
                from report_prettier6604 import audit
                summary, _, _ = audit(raw, json.loads((ROOT/'configs/prettier6604-backbone.json').read_text()))
            else:
                from prettier6604_monitor_pairs import inspect_run
                summary = inspect_run(raw, 'continuous')
            from report_sandbox_runtime import write_report
            output.mkdir(parents=True, exist_ok=False)
            summary['runtime_metrics'] = write_report(raw, output)
            write(output/'summary.json', summary)
    else:
        from report_xarray6992 import report as python_report
        python_report(raw, output)
    summary = read(output/'summary.json')
    if cfg.get('task_endpoint_metrics'):
        task=read(raw/'result.json')
        summary['endpoint_metrics']=task['endpoint_metrics']
        summary['host_vmm_collector']=task['host_vmm_collector']
        summary['task_window']={key:task[key] for key in ('schedule_start_monotonic_ns','schedule_end_monotonic_ns','schedule_elapsed_ns','actions_download_elapsed_ns','time_scope')}
        (output/'summary.json').write_text(json.dumps(summary,indent=2)+'\n')
    if cfg.get('host_file_monitor'):
        if cfg.get('host_current_only') and cfg.get('monitor_mode')=='off':
            if (receipt['host_file_monitor']['status']!='NOT_REQUESTED' or
                    receipt['host_file_monitor']['host_sampling']!='off' or
                    outer['host_file_creation']['host_sampling']!='off' or
                    outer['host_file_creation']['before_guest_counters'] is not None or
                    outer['host_file_residency']['status']!='NOT_REQUESTED' or
                    (directory/'host-file').exists() or (child/'host-file-residency.json').exists()):
                raise ValueError('current-only monitor-off contains sampling or lacks explicit off evidence')
            summary['host_file']=dict(status='NOT_REQUESTED',host_sampling='off',report=None,curve=None,
                primary_metric='memory.current',file_peak_bytes=None,current_peak_bytes=None,
                current_before_guest_bytes=None,current_peak_increase_bytes=None,
                scope='Same fresh measurement group and accounting; host sampling disabled, memory not measured')
        else:
            from report_host_file import report as host_report
            if cfg.get('host_current_only') or receipt.get('expanded_files'):
                host_summary=host_report(directory/'host-file', None, output/'host-file', creation_path=child/'result.json')
            else:
                host_summary=host_report(directory/'host-file', child/'host-file-residency.json', output/'host-file')
            summary['host_file']=dict(report='host-file/summary.json',curve='host-file/overview.png',
                                      file_peak_bytes=host_summary['file_peak_bytes'],scope=host_summary['scope'],
                                      primary_metric=host_summary['primary_metric'],
                                      current_peak_bytes=host_summary['current_peak_bytes'],
                                      current_before_guest_bytes=host_summary['current']['before_guest_bytes'],
                                      current_peak_increase_bytes=host_summary['current']['after_service_ready_peak_increase_bytes'])
        (output/'summary.json').write_text(json.dumps(summary,indent=2)+'\n')
    if cfg.get('host_shared_files'):
        from host_rollout_shared import report as shared_report
        shared = shared_report(raw, output/'shared-files')
        summary['shared_files']=dict(report='shared-files/REPORT.md',summary='shared-files/summary.json',
            original_paths_elapsed_ns=shared['original_paths_elapsed_ns'],query_elapsed_ns=shared['query_elapsed_ns'],
            rollout_includes_query=True,scope=shared['scope'])
        (output/'summary.json').write_text(json.dumps(summary,indent=2)+'\n')
    if receipt.get('persistent_input'):
        q=receipt['input_file_check']
        assert receipt['input_file_validation']=='PASS' and q['status']=='OBSERVED' and q['shortfall_bytes']==0
        assert q['phase']=='AFTER_ISOLATED_RUNTIME_CLEANUP' and q['start_monotonic_ns']>=receipt['isolated_runtime_end_monotonic_ns']
        assert (q['group'],q['group_id'])==(receipt['input_import']['group'],receipt['input_import']['group_id'])
        summary['persistent_input']={k:receipt[k] for k in ('measurement_scope','source_preparation','input_import',
            'isolated_runtime_end_monotonic_ns','input_file_check','input_file_validation')}
        (output/'summary.json').write_text(json.dumps(summary,indent=2)+'\n')
    if receipt.get('local_no_proxy'):
        summary['local_no_proxy']=receipt['local_no_proxy']
        (output/'summary.json').write_text(json.dumps(summary,indent=2)+'\n')
    write(output/'result.json', dict(status='PASS', task_id=summary.get('task_id','tool-interface-demo') if receipt.get('workflow')=='tool-capture-demo' else cfg['task_id'], rollout=cfg['rollout'],
        raw=str(raw), source_workflow=str(directory), source_status=outer['status'],
        strict_replay_status=summary.get('strict_replay_status',summary.get('replay',{}).get('strict_output_status','PASS')),
        official_task_status=summary.get('official_task_status','NOT_RUN') if receipt.get('workflow')=='tool-capture-demo' else read(raw/'result.json').get('official_task_status', 'SEE_TASK_SUMMARY'),
        online_task_status=summary.get('task_outcome'),
        scope='configured task capture/frozen replay; task outcome separate from platform status' if summary.get('task_id')!='tool-interface-demo' else 'actual tool capture/freeze/replay; no model inference or benchmark task acceptance' if receipt.get('workflow')=='tool-capture-demo' else 'platform replay and report; original model task outcomes remain separate', cleanup=outer['cleanup']))
    return output


def run(cfg, tool_capture=False, agent_config=None, task_config=None, replay_source=None, physical_after=None, persistent_seed=None):
    if any((tool_capture, agent_config, task_config, replay_source, physical_after,)):
        raise ValueError('only frozen workload replay is supported by the consolidated platform')
    started=time.monotonic_ns()
    local_no_proxy=os.environ.get('ASB_LOCAL_NO_PROXY')=='on'
    local_check=os.environ.get('ASB_LOCAL_NO_PROXY_CHECK')=='on'
    if local_check and not local_no_proxy:raise ValueError('short check requires local-no-proxy')
    if local_check and cfg['task_id']!='prettier__prettier-6604':raise ValueError('short check remains Prettier-only')
    if local_check and cfg['rollout']!='single':raise ValueError('short check requires a single guest')
    if local_check and cfg.get('monitor_mode')=='off':raise ValueError('short check requires sampling-on config')
    if local_no_proxy:
        from prettier_no_proxy import require_mode,check_cache
        require_mode(cfg,persistent_seed)
    if persistent_seed:
        from host_persistent_input import single_config,owned
        single_config(cfg,local_no_proxy=local_no_proxy)
        if any((tool_capture,agent_config,task_config,replay_source,physical_after)):
            raise ValueError('persistent input is limited to ordinary current-only tasks')
        persistent_seed=owned(persistent_seed)
    host_group=None
    host_off=cfg.get('host_current_only') and cfg.get('monitor_mode')=='off'
    if cfg.get('host_file_monitor'):
        from host_file_monitor import measurement_group
        host_group,_=measurement_group()
    persistent_grpo=bool(persistent_seed and cfg['rollout']=='grpo')
    ready = preflight(cfg,**(dict(offline=True) if persistent_grpo else {}),tool_capture=tool_capture,agent_config=agent_config,task_config=task_config,replay_source=replay_source,physical_after=physical_after)
    out = Path(cfg['output_root'])/(time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())+'-'+str(os.getpid()))
    os.umask(0o077); out.mkdir(parents=True, exist_ok=False)
    write(out/'effective-config.json', cfg); write(out/'preflight.json', ready)
    code=out/'workflow-code';code.mkdir()
    sources=('platform_tasks.py', 'use_platform.py', 'use-platform.sh')
    if cfg.get('host_file_monitor'):
        sources+=('host_file_monitor.py','experiment_memory.py','report_host_file.py','run_host_file_workflow.py','run-host-file-monitor.sh')
    if persistent_seed:sources+=('host_persistent_input.py',)
    if local_no_proxy:sources+=('prettier_no_proxy.py',)
    if cfg.get('task_endpoint_metrics'):
        from external_task_metrics import SNAPSHOT_FILES
        sources+=SNAPSHOT_FILES
    if cfg.get('host_prefix_count'):sources+=('host_prefix_compare.py',)
    if cfg.get('host_shared_files'):sources+=('host_rollout_shared.py','host_rootfs_layers.py','host_prefix_compare.py','run_host_file_restore.py','host_scaling.py')
    for name in sources:
        shutil.copy2(ROOT/'scripts'/name,code/name)
    write(out/'workflow-version.json',dict(git_commit=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip(),
        code_sha256={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in code.iterdir()},
        scope='executed dispatcher sources; controller and frozen input versions retained by the isolated child'))
    profile = TASKS[cfg['task_id']]
    cache_root = 'prettier6604' if profile == 'prettier6604' else 'sphinx-backbone' if profile == 'sphinx7590' else 'python-backbone'
    cache = ROOT/'.artifacts'/cache_root/('platform-cache-'+out.name)
    if persistent_seed:cache=persistent_seed
    prepare = [sys.executable, '-B', str(ROOT/'scripts/prepare_prettier6604_cache.py'), str(cache)]
    if cfg.get('cache_backup_directory'): prepare += ['--source-backup-directory', cfg['cache_backup_directory'], '--task-profile', profile]
    result = dict(status='FAIL', workflow='tool-capture-demo' if tool_capture else 'configured-task-v2', task_id='tool-interface-demo' if tool_capture else cfg['task_id'], rollout=cfg['rollout'])
    if os.environ.get('ASB_HOST_EXPANDED_FILES')=='on':result['expanded_files']=True
    if local_check:result['local_no_proxy_check']=True
    if persistent_seed:
        from host_persistent_input import SCOPE
        result.update(persistent_input=True,input_directory=str(cache),measurement_scope=SCOPE,
            workflow_timing_scope='Grouped preflight, import, runtime, cleanup, input query and report; external archive restoration excluded')
    if host_off:result['host_file_monitor']=dict(status='NOT_REQUESTED',host_sampling='off')
    stage = 'cache-prepare'
    print('status=RUNNING result_dir='+str(out), flush=True)
    def call(argv, label, timeout):
        with (out/(label+'.log')).open('x') as log:
            subprocess.run(argv, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, timeout=timeout, check=True)
    host_monitor=None
    try:
        if host_group and not host_off:
            from host_file_monitor import HostFileMonitor
            host_monitor=HostFileMonitor(out/'host-file',host_group,include_pss=not (cfg.get('host_shared_files') or cfg.get('host_current_only')))
        if persistent_seed:
            from host_persistent_input import run_phase,validate_seed
            stage='persistent-import'
            assert read(cache/'source.json')['task_id']==cfg['task_id']
            run_phase('import',cache,300)
            seed,_=validate_seed(cache,task_id=cfg['task_id'])
            if local_no_proxy:result['local_no_proxy']=check_cache(cache/'input/env',task_id=cfg['task_id'])
            result['input_import']={k:seed[k] for k in ('profile','task_id','group','group_id','import_start_monotonic_ns',
                'import_end_monotonic_ns','scratch_removed_before_runtime')}
            result['source_preparation']=read(cache/'source.json')
            if persistent_grpo:
                # Import removes the verified restore scratch. Apply the unchanged
                # 16 GiB runtime budget only after that release, before allocation.
                stage='runtime-preflight'
                result['runtime_preflight']=preflight(cfg)
        else:call(prepare, stage, 300)
        stage = 'isolated-runtime'
        _, live = commands(cfg, cache,tool_capture,agent_config=agent_config,task_config=task_config,replay_source=replay_source,physical_after=physical_after,
            **(dict(persistent_input=True) if persistent_seed else {}))
        if local_check:live+=['--local-no-proxy-check']
        call(live, stage, 1300)
        if persistent_seed:result['isolated_runtime_end_monotonic_ns']=time.monotonic_ns()
        matches = re.findall(r'status=PASS result_dir=(\S+)', (out/(stage+'.log')).read_text())
        storage_root='storage-isolated-service'
        children = [Path(p) for p in matches if Path(p).parent == ROOT/'.artifacts'/storage_root]
        if len(set(children)) != 1: raise ValueError('expected one owned isolated runtime result')
        result['storage_result_dir'] = str(children[0])
        if persistent_seed:
            stage='input-file-check'
            outer=read(children[0]/'result.json');creation=outer['host_file_creation'];sync=outer['persistent_input_preparation_sync']
            if local_no_proxy:
                if outer['local_no_proxy']['guest_check']!='PASS':raise ValueError('missing guest no-proxy evidence')
                result['local_no_proxy']=outer['local_no_proxy']
            assert outer['status']=='PASS' and outer['cleanup']['owned_container_removed']
            assert outer['persistent_cache_seed']['task_id']==cfg['task_id']
            assert (seed['group'],seed['group_id'])==(outer['persistent_cache_seed']['group'],outer['persistent_cache_seed']['group_id'])
            assert seed['group']==creation['cgroup']==str(host_group)
            assert seed['import_end_monotonic_ns']<sync['start_monotonic_ns']<=sync['end_monotonic_ns']<creation['verified_before_guest_creation_ns']
            assert sync['status']=='PASS'
            if host_off:
                assert creation['host_sampling']=='off' and creation['before_guest_counters'] is None
            else:assert creation['before_guest_counters'] is not None
            if local_check:result['input_file_validation']='NOT_REQUESTED_SHORT_CHECK'
            else:
                from host_persistent_input import observe_input
                q=observe_input(cache,host_group,out/'input-file-residency.json',task_id=cfg['task_id'])
                q.update(phase='AFTER_ISOLATED_RUNTIME_CLEANUP',task_id=cfg['task_id'])
                (out/'input-file-residency.json').write_text(json.dumps(q,indent=2)+'\n')
                result['input_file_check']=q
                passed=q['status']=='OBSERVED' and q['shortfall_bytes']==0
                result['input_file_validation']='PASS' if passed else 'INCOMPLETE'
                if not passed:raise ValueError('Input residency query failed or found a shortfall; task result retained')
        result['status'] = 'PASS'
    except Exception as exc:
        result.update(error=repr(exc), failed_stage=stage); (out/'failure.txt').write_text(traceback.format_exc())
    finally:
        if host_monitor:
            try:
                result['host_file_monitor']=host_monitor.stop()
                if persistent_seed and result['host_file_monitor']['status']!='PASS':
                    result['status']='FAIL';result.setdefault('failed_stage','host-sampling')
            except Exception as exc:result.update(status='FAIL',host_monitor_error=repr(exc))
        if not persistent_seed and (cache/'resources.json').exists():
            try:
                call([sys.executable, '-B', str(ROOT/'scripts/prepare_prettier6604_cache.py'), str(cache), '--release'], 'cache-release', 90)
                result['cache_released'] = read(cache/'resources.json')['released']
            except Exception as exc: result.update(status='FAIL', cache_release_error=repr(exc))
    write(out/'result.json', result)
    if result['status'] == 'PASS':
        try:
            destination=report(out, out.parent/('report-'+out.name))
            result.update(report_dir=str(destination),**{k:v for k,v in read(destination/'result.json').items()
                if k in ('strict_replay_status','official_task_status','cleanup')})
        except Exception as exc:
            result.update(status='FAIL', failed_stage='report', error=repr(exc))
            (out/'report-failure.txt').write_text(traceback.format_exc())
        (out/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    if persistent_seed and result['status']=='PASS':
        try:
            run_phase('release-input',cache,120);result['cache_released']=read(cache/'seed.json')['released']
            assert result['cache_released'] and not (cache/'input').exists()
        except Exception as exc:result.update(status='FAIL',failed_stage='persistent-cleanup',error=repr(exc))
    if persistent_seed:
        result['workflow_elapsed_ns']=time.monotonic_ns()-started
        (out/'result.json').write_text(json.dumps(result,indent=2)+'\n')
    print('status='+result['status']+' result_dir='+str(out), flush=True)
    return 0 if result['status'] == 'PASS' else 1
