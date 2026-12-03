"""Replay the saved agent commands, including their unsuccessful exploration.

The single mode runs the full backbone. The early mode uses Xarray's actual
saved common prefix and three different sampled continuations. Storage and VM
save/restore are the same paths as the C1 checkpoint experiments.
"""
import json
import time
from pathlib import Path

from native_e1 import ROOT, save
from native_stages import observe
from memory_footprint import trim_controller


SOURCES = {
    'xarray-6992': 'testbed/xarray/core/dataset.py',
    'sphinx-7590': 'testbed/sphinx/domains/cpp.py',
    'prettier-6604': 'testbed/src/language-js/needs-parens.js',
}


def replay(parent, sessions, work, output, raw, packed, system, pair, args, start_ns):
    task = args.agent_task
    manifest = json.loads((ROOT/'benchmarks/fixtures/sparse-agent'/f'{task}.json').read_text())
    fixture = json.loads((packed.parent/'fixture.json').read_text())
    label = f'agent-replay-{pair}-{args.variant}'
    mark = args.phase_hook
    setup_start = time.perf_counter_ns()
    parent.call('agent-setup', env=fixture['env'], baseline=manifest['baseline'], discover=False)
    task_ready = time.perf_counter_ns()
    mark('task-ready')
    rows, checkpoints = [], []
    segments = {s['name']: s['actions'] for s in manifest['segments']}
    backbone = manifest['rollouts']['backbone']
    if args.agent_mode == 'early' and task != 'xarray-6992':
        raise ValueError('Only Xarray has the saved early continuations in this input manifest')

    def execute(session, names, role, checkpoint_each=False):
        actions = [(name, action) for name in names for action in segments[name]]
        result = []
        begin = time.perf_counter_ns()
        for n, (segment, action) in enumerate(actions):
            started = time.perf_counter_ns()
            value = session.call('agent-action', command=action['command'],
                                 timeout_seconds=manifest['timeout_seconds'])
            ended = time.perf_counter_ns()
            row = dict(role=role, segment=segment, step=action['step'],
                       command=action['command'], expected_exit=action['expected_exit'],
                       expected_exit_matches=value['exit_code'] == action['expected_exit'],
                       start_ns=started, end_ns=ended, host_ns=ended-started, tool=value)
            result.append(row)
            if value['timeout']:
                save(output/f'{label}-{role}-timeout.json', result)
                raise TimeoutError((task, segment, action['step']))
            print(task, role, segment, action['step'], value['exit_code'],
                  round(value['elapsed_ns']/1e6, 2), flush=True)
            if role == 'parent' and not rows and n == 0:
                first_tool_end.append(ended)
            if checkpoint_each and n < len(actions)-1:
                cp_start = time.perf_counter_ns()
                cp = session.checkpoint([], len(checkpoints)+1)
                checkpoints.append(dict(after=f'{segment}/{action["step"]}',
                    start_ns=cp_start, end_ns=time.perf_counter_ns(), checkpoint=cp))
        end = time.perf_counter_ns()
        save(output/f'{label}-{role}-actions.json', result)
        return dict(role=role, actions=result, start_ns=begin, end_ns=end,
                    wall_ns=end-begin, tool_ns=sum(r['host_ns'] for r in result))

    def validate(session, index):
        role = 'parent' if index == 0 else f'child{index}'
        files = session.call('agent-files')
        path = output/f'{label}-{role}-files.json'
        save(path, files)
        verified = session.call('agent-verify', files=files)
        return dict(role=role, artifact=path.name, **verified)

    first_tool_end = []
    prefix = backbone if args.agent_mode == 'single' else backbone[:2]
    parent_run = execute(parent, prefix, 'parent', checkpoint_each=True)
    rows.extend(parent_run['actions'])
    if args.agent_mode == 'single':
        cp_start = time.perf_counter_ns()
        cp = parent.checkpoint([], len(checkpoints)+1)
        checkpoints.append(dict(after='final', start_ns=cp_start,
                               end_ns=time.perf_counter_ns(), checkpoint=cp))
        end = time.perf_counter_ns()
        mark('replay-complete')
        finish_cpu = int(next(line.split()[1] for line in
            (Path('/sys/fs/cgroup')/label/'cpu.stat').read_text().splitlines()
            if line.startswith('usage_usec ')))
        if getattr(args, 'source_cache', None):
            args.source_cache.reclaim('agent-complete')
        trim_controller()
        memory = observe([parent], output, label, SOURCES[task])
        verification = [validate(parent, 0)]
        parent.call('agent-teardown')
        fanout = None
    else:
        from demand_branch import branch
        args.trajectory_prepared = True
        args.generation = len(checkpoints)+1
        args.replay_observe_file = SOURCES[task]
        def suffix(session, index):
            names = backbone[2:] if index == 0 else [f'early_{index}_inspect', f'early_{index}_finish']
            return execute(session, names, 'parent' if index == 0 else f'child{index}')
        args.replay_suffix = suffix
        args.replay_validate = validate
        fanout = branch(parent, sessions, work, output, raw, packed, system, args)
        memory = fanout['memory']
        verification = fanout['isolation']
        end = fanout['suffix_completed_ns']
        # The phase is captured before memory observation and artifact reads.
        trend = [json.loads(line) for line in (work/'trend.jsonl').read_text().splitlines()]
        finish_cpu = min(trend, key=lambda p: abs(p['ns']-end))['cpu']['usage_usec']
    return dict(schema_version=1, task=task, mode=args.agent_mode,
        manifest=f'benchmarks/fixtures/sparse-agent/{task}.json',
        setup_ns=task_ready-setup_start, task_ready_ns=task_ready-start_ns,
        first_tool_end_ns=first_tool_end[0]-start_ns,
        start_ns=start_ns, end_ns=end, wall_ns=end-start_ns,
        finish_cpu_us=finish_cpu, parent=parent_run,
        ordinary_total_ns=sum(c['end_ns']-c['start_ns'] for c in checkpoints),
        checkpoints=checkpoints, fanout=fanout, memory=memory, verification=verification)
