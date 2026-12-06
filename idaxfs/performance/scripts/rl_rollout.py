"""Selected real Exp3 paths on IDAX/OverlayBD, with GRPO, BPO and prefix-tree replay.

Only the scheduler is new. Checkpoint, persistent migration, registration and
prefault use the existing native implementation. No checkpoint is invented at
individual tool boundaries. Completed leaves remain live until observation.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import copy
import json
import os
from pathlib import Path
import shutil
import time

from native_e1 import ROOT, Guest, Native, OverlayBD, run, save
from native_e2 import close_runtime
from native_stages import cold_fixture, durable
from native_memory import save_memory, restore_memory, validate_registration
from native import NativeBindings
from native_catalog import NativeCatalog
from prepared_catalog import PreparedCatalog, policy
from memory_footprint import phase, trim_controller
from sparse_agent import Monitor, processes, launch_records
from agent_replay import SOURCES


ROLES = ['backbone', *[f'early_{i}' for i in range(1, 4)], *[f'late_{i}' for i in range(1, 4)]]
CPU_PARTITIONS = [[2*i, 2*i+1] for i in range(7)]


def split_prefix(paths, roles, offset):
    common = []
    while all(offset+len(common) < len(paths[r]) for r in roles):
        name = paths[roles[0]][offset+len(common)]
        if any(paths[r][offset+len(common)] != name for r in roles[1:]):
            break
        common.append(name)
    offset += len(common)
    if len(roles) == 1:
        assert offset == len(paths[roles[0]])
        return common, offset, []
    assert all(offset < len(paths[r]) for r in roles), 'strict-prefix rollout'
    groups = {}
    for role in roles:
        groups.setdefault(paths[role][offset], []).append(role)
    ordered = list(groups.values())
    primary = next((i for i, group in enumerate(ordered) if 'backbone' in group), 0)
    ordered.insert(0, ordered.pop(primary))
    assert len(ordered) > 1
    return common, offset, ordered


def selected_manifest(manifest, count=7):
    roles = ROLES if count == 7 else ['backbone', 'early_1', 'early_2', 'late_1'] if count == 4 else None
    if roles is None:
        raise ValueError('rollout count must be 4 or 7')
    value = copy.deepcopy(manifest)
    value['rollouts'] = {role: manifest['rollouts'][role] for role in roles}
    return value


def schedule_counts(manifest, strategy):
    roles = list(manifest['rollouts'])
    paths = manifest['rollouts']
    counts = {s['name']: len(s['actions']) for s in manifest['segments']}
    names = []
    saves = 0
    if strategy == 'grpo':
        names = [s for r in roles for s in paths[r]]
    elif strategy == 'bpo':
        names = paths['backbone'] + [s for r in roles[1:] for s in paths[r][2 if r.startswith('early') else 4:]]
        saves = 2
    else:
        def walk(roles, offset):
            nonlocal saves
            common, offset, groups = split_prefix(paths, roles, offset)
            names.extend(common)
            if groups:
                saves += 1
                for group in groups:
                    walk(group, offset)
        walk(roles, 0)
    return dict(segments=len(names), actions=sum(counts[s] for s in names),
                saves=saves, restores=0 if strategy == 'grpo' else len(roles)-1, leaves=len(roles))


def sample(work, output, raw, packed, system, pair, args, session_type):
    from checkpoint_implementation import capture
    from demand_fanout import direct_fds
    from startup_inputs import cold_file
    task, strategy = args.agent_task, args.agent_mode
    catalog_restore = getattr(args, 'catalog_restore', 'independent')
    if system != 'native':catalog_restore='independent'
    if catalog_restore == 'reuse' and not hasattr(PreparedCatalog, 'verify_reuse'):
        raise ValueError('catalog reuse requires the current native controller')
    manifest_path = ROOT/'performance/fixtures/rl-rollout'/f'{task}.json'
    manifest = selected_manifest(json.loads(manifest_path.read_text()), getattr(args, 'rollout_count', 7))
    selected_roles = list(manifest['rollouts'])
    cpu_partitions = CPU_PARTITIONS[:len(selected_roles)]
    fixture = json.loads((packed.parent/'fixture.json').read_text())
    paths = manifest['rollouts']
    segments = {s['name']: s['actions'] for s in manifest['segments']}
    label = f'agent-replay-{pair}-{args.variant}'
    sessions, snapshots, segment_rows, actions, starts, restores = [], [], [], [], [], []
    leaves = {}
    result = dict(schema_version=1, task=task, strategy=strategy, system=system,
                  variant=args.variant, pair=pair, expected=schedule_counts(manifest, strategy),
                  configuration=dict(io_trace=getattr(args,'io_trace',False), cache_pages=getattr(args,'cache_pages',False), rollout_count=len(selected_roles), roles=selected_roles, vcpus=2, ram_mib=3072, vcpu_partitions=cpu_partitions,
                      control_cpus=list(range(16,24)), reporting_order=args.reporting_order,
                      catalog_format=args.catalog_format, source_bindings=args.source_bindings,
                      min_native_bytes=args.min_native_bytes, source_policy=args.source_policy,
                      dense_hint_bytes=args.dense_hint_bytes, reclaim=args.reclaim,
                      ram_writeback=args.ram_writeback, prepare_mode=args.prepare_mode,
                      catalog_retirement=args.catalog_retirement, catalog_restore=catalog_restore, ksm=False),
                  actions=actions, segments=segment_rows, starts=starts, snapshots=snapshots,
                  restore_groups=restores, phases=[], cache_boundaries=[])
    work.mkdir()
    result['implementation_inventory'] = capture(ROOT, output, label, args)
    save(output/f'{label}-manifest.json', manifest)
    monitor = Monitor(Path('/sys/fs/cgroup')/label, sessions, work, memory=False)
    cache = None
    prepared = None

    def mark(name):
        phase(result, name, monitor)

    def session_args(slot):
        value = copy.copy(args)
        value.vcpu_cpus = cpu_partitions[slot]
        return value

    def create(slot, role):
        begin = time.perf_counter_ns()
        s = session_type(work/f'vm-{slot}', raw, packed, system, session_args(slot))
        sessions.append(s)
        s.slot, s.role = slot, role
        s.descriptors, s.compact = args.descriptors, args.compact
        s.min_native_bytes = args.min_native_bytes
        s.prepared, s.catalog_format = prepared, args.catalog_format
        s.catalog_input_path = args.prepared if system == 'native' else None
        initial=s.initial_catalog([], raw.stat().st_size)
        s.initial_metrics=initial
        if s.catalog:
            source_policy = dict(enabled=True, ranges=s.catalog.dense_ranges,
                                 **{'dense-hint-bytes': args.dense_hint_bytes})
            s.guest.vm.qmp.execute('x-idax-source-policy', source_policy)
            s.guest.source_policy = source_policy
            s.call('catalog-policy-cache', enabled=args.hint_cache == 'on')
        s.memory_optimized = s.guest.active_descriptors = system == 'native'
        s.call('mapping-ready')
        fs_ready = time.perf_counter_ns()
        s.call('agent-setup', env=fixture['env'], baseline=manifest['baseline'], discover=False)
        end = time.perf_counter_ns()
        starts.append(dict(slot=slot, role=role, start_ns=begin, fs_ready_ns=fs_ready,
                           end_ns=end, startup_ns=fs_ready-begin, task_setup_ns=end-fs_ready,
                           initial=initial))
        if getattr(args, 'io_trace', False):
            result['cache_boundaries'].append(dict(boundary='before-first-tool', slot=slot, role=role,
                host_ns=time.perf_counter_ns(), guest=s.call('agent-page-cache')))
        return s

    def execute(s, names, role):
        for name in names:
            begin = time.perf_counter_ns()
            rows = []
            for action in segments[name]:
                traced_actions=(('trace_index_state/003',) if task=='xarray-6992' else
                    ('read_repo/001','read_repo/004','read_typescript/001','read_typescript/002','core_patch/006',
                     'core_verify/002','backbone_finish/001','backbone_finish/003','early_inspect/001',
                     'late_inspect/001') if task=='prettier-6604' else ())
                traced_role=role=='backbone' or (task=='prettier-6604' and role in ('early_1','late_1'))
                diagnostic=(getattr(args,'tool_diagnostic',False) and traced_role and
                    name+'/'+str(action['step']) in traced_actions and system=='native')
                if diagnostic:
                    before=dict(guest=s.call('agent-counters'),catalog=s.call('catalog-state'),
                                host=s.guest.vm.qmp.execute('x-idax-query-mapping'))
                    if s.guest.lightweight_features.get('tail_read'):
                        before['lightweight']=s.call('catalog-lightweight-stats')
                    s.call('trajectory-lightweight',bench='lightweight',action='trace-functions',enabled=True)
                    if task=='prettier-6604':s.call('catalog-access-trace',enabled=True)
                io_probe=host_probe=None
                if diagnostic and name+'/'+str(action['step']) in ('read_repo/001','read_typescript/001','core_patch/006','backbone_finish/001','early_inspect/001','late_inspect/001'):
                    from block_io_probe import BlockIOProbe
                    io_probe=BlockIOProbe(output,label+'-'+name+'-'+str(action['step']))
                    from lightweight_host_probe import HostProbe
                    host_probe=HostProbe([s],output,label+'-'+name+'-'+str(action['step']),
                                         fault_waits=True,filter_threads=True)
                schedule_trace=diagnostic and role=='backbone' and (
                    (name=='read_typescript' and action['step'] in ('001','002')) or
                    (name=='backbone_finish' and action['step']=='003'))
                if schedule_trace:s.call('trajectory-lightweight',bench='lightweight',action='trace-schedule',enabled=True)
                start = time.perf_counter_ns()
                backend_io_before = None
                if getattr(args, 'io_trace', False):
                    from metrics import daemon_pid
                    backend_pid = s.backend.pid if system == 'native' else daemon_pid(s.backend.process.pid, 'uvm-ublk-daemon')
                    backend_io_path = Path(f'/proc/{backend_pid}/io')
                    backend_io_before = {k:int(v) for k,v in (line.split(':') for line in backend_io_path.read_text().splitlines())}
                try:
                    value = s.call('agent-action', command=action['command'],
                                   timeout_seconds=manifest['timeout_seconds'], io_trace=getattr(args,'io_trace',False))
                finally:
                    end = time.perf_counter_ns()
                    host_trace=host_probe.close() if host_probe else None
                    io_trace=io_probe.close() if io_probe else None
                if 'trace' in value:
                    import gzip
                    trace_name = f'{label}-{role}-{name}-{action["step"]}-io.txt.gz'
                    with gzip.open(output/trace_name, 'wt') as stream:
                        stream.write(value.pop('trace'))
                    value['io_trace_artifact'] = trace_name
                if backend_io_before is not None:
                    backend_io_after = {k:int(v) for k,v in (line.split(':') for line in backend_io_path.read_text().splitlines())}
                    value['io']['backend'] = {k:v-backend_io_before[k] for k,v in backend_io_after.items()}
                row = dict(role=role, slot=s.slot, segment=name, step=action['step'],
                           command=action['command'], expected_exit=action['expected_exit'],
                           expected_exit_matches=value['exit_code'] == action['expected_exit'],
                           start_ns=start, end_ns=end, host_ns=end-start, tool=value)
                if diagnostic:
                    schedule=None
                    if schedule_trace:
                        schedule=s.call('trajectory-lightweight',bench='lightweight',action='trace-schedule',enabled=False)
                        schedule_path=output/(label+'-'+name+'-'+str(action['step'])+'-schedule.txt')
                        schedule_path.write_text(schedule.pop('trace'))
                        schedule['trace']=schedule_path.name
                    trace=s.call('trajectory-lightweight',bench='lightweight',action='trace-functions',enabled=False)
                    trace_name='first-import' if task=='xarray-6992' else name+'-'+str(action['step'])
                    trace_path=output/(label+'-'+trace_name+'-trace.txt')
                    trace_path.write_text(trace['trace'])
                    row['diagnostic']=dict(before=before,after=dict(guest=s.call('agent-counters'),
                        catalog=s.call('catalog-state'),host=s.guest.vm.qmp.execute('x-idax-query-mapping')),
                        trace=str(trace_path),guest_function_stats=trace['cpu_stats'])
                    if schedule is not None:row['diagnostic']['schedule']=schedule
                    if task=='prettier-6604':
                        access=s.call('catalog-access-trace',enabled=False)
                        access_path=output/(label+'-'+trace_name+'-access-trace.txt')
                        access_path.write_text(access['trace'])
                        row['diagnostic']['source_access']=dict(trace=access_path.name,
                                                                cpu_stats=access['cpu_stats'])
                    if s.guest.lightweight_features.get('tail_read'):
                        row['diagnostic']['after']['lightweight']=s.call('catalog-lightweight-stats')
                    if io_trace:row['diagnostic']['block_io']=io_trace
                    if host_trace:row['diagnostic']['host_functions']=host_trace
                actions.append(row)
                rows.append(row)
                if value['timeout']:
                    raise TimeoutError((task, role, name, action['step']))
            end = time.perf_counter_ns()
            segment_rows.append(dict(role=role, slot=s.slot, segment=name,
                start_ns=begin, end_ns=end, tool_ns=sum(r['host_ns'] for r in rows), actions=len(rows)))
            print(task, strategy, args.variant, role, name, round((end-begin)/1e9, 3), flush=True)

    def checkpoint(s, name):
        directory = work/(f'cut-{name}' if strategy == 'tvcache-parallel' else f'cut-{len(snapshots)+1}')
        directory.mkdir()
        begin = time.perf_counter_ns()
        s.call('unmount-host')
        unmounted = time.perf_counter_ns()
        diagnostic=getattr(args,'checkpoint_diagnostic',False) and s.catalog is not None
        if diagnostic:
            s.call('profile',enabled=True,handoff_trace=True);s.guest.catalog_diagnostic=True
        with s.catalog.frozen() if s.catalog else nullcontext():
            cp = s.checkpoint([], len(snapshots)+1, fanout=True, hold_frozen=True)
            sealed = time.perf_counter_ns()
            hot = s.catalog.hot() if s.catalog else None
            hot_done=time.perf_counter_ns()
        if diagnostic:
            cp['function_profile']=s.call('profile',enabled=False)
            s.guest.catalog_diagnostic=False
        disk = directory/'disk.json'
        durable(disk, json.loads(Path(cp['snapshot']).read_text()))
        disk_done=time.perf_counter_ns()
        record = save_memory(s.guest, directory/'memory', [packed/'base.data', *work.rglob('*.data'),
            *work.rglob('*.nodes'),*packed.parent.glob('*.nodes')], hot_ranges=hot)
        memory_done = time.perf_counter_ns()
        catalog = s.catalog.save_prepared_state(directory/'memory/catalog.json') if s.catalog else None
        root = directory/'root.qcow2'
        run('cp', '--reflink=auto', s.work/'vm/main.qcow2', root)
        with root.open('rb') as stream:
            os.fsync(stream.fileno())
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        saved = time.perf_counter_ns()
        s.guest.vm.qmp.execute('cont')
        s.call('thaw')
        end = time.perf_counter_ns()
        entry = dict(name=name, parent_slot=s.slot, start_ns=begin, saved_ns=saved, end_ns=end,
            save_ns=saved-begin, pause_ns=end-begin, unmount_ns=unmounted-begin,
            checkpoint_ns=sealed-unmounted, memory_stage_ns=memory_done-sealed,
            tail_ns=saved-memory_done, checkpoint=cp, memory=record, catalog=catalog,
            pre_memory_profile=dict(hot_ns=hot_done-sealed,disk_ns=disk_done-hot_done,
                hot=getattr(s.catalog,'last_hot_metrics',None)),
            disk=str(disk), root=str(root))
        snapshots.append(entry)
        if getattr(args, 'io_trace', False):
            result['cache_boundaries'].append(dict(boundary='after-checkpoint', cut=name, slot=s.slot, role=s.role,
                host_ns=time.perf_counter_ns(), guest=s.call('agent-page-cache')))
        mark('saved-'+name)
        return entry

    def restore_group(parent, snap, roles):
        from prefault_group import PrefaultGroup
        from native_memory import prefault, merge_ranges
        begin = time.perf_counter_ns()
        group = None
        future = None
        owner = None
        source_result = None
        catalog_template = None
        catalog_preparation = None
        first_slot = len(sessions)
        record = snap['memory']
        if catalog_restore == 'reuse':
            catalog_started = time.perf_counter_ns()
            # The template is loaded from this cut's durable state, never from
            # the advancing parent's delta. Its bindings are only a constructor
            # context; each child receives its own bindings in fork().
            catalog_template = NativeCatalog.restore_prepared_state(
                parent.bindings, snap['catalog']['path'], base=prepared)
            catalog_preparation = dict(catalog_template.restore_metrics,
                wall_ns=time.perf_counter_ns()-catalog_started)
        if system == 'native':
            # A delayed BPO cut may outlive a binding in the advancing parent.
            # Never prepare old coordinates against a different generation.
            group = PrefaultGroup(record)
            keys = ('index','generation','device','inode','offset','length','file-offset')
            live = {tuple(b[k] for k in keys) for b in parent.guest.vm.qmp.execute('x-query-idax')}
            parent_valid = all(tuple(b[k] for k in keys) in live for b in record['bindings'])
            owner = 'parent' if parent_valid else 'children-shared'

        def prepare_parent():
            nonlocal source_result
            start = time.perf_counter_ns()
            parent.guest.prefault_group = group
            try:
                ranges=(group.ranges if hasattr(group,'ranges') else merge_ranges(record['hot_ranges'], gap=64<<10))
                # Alias slots may have been reused by an advancing parent.
                # Their shared preparation is checked against each child's
                # restored window table; linear sources retain parent overlap.
                ranges=getattr(group,'parent_ranges',ranges)
                value = prefault(parent.guest, ranges, source_only=True)
                source_result = dict(start_ns=start, elapsed_ns=time.perf_counter_ns()-start, result=value)
                return group
            finally:
                parent.guest.prefault_group = None

        def restore(index_role):
            index, role = index_role
            start = time.perf_counter_ns()
            slot = selected_roles.index(role) if strategy == 'tvcache-parallel' else first_slot+index
            s = session_type.__new__(session_type)
            s.work = work/f'vm-{slot}'
            s.work.mkdir()
            s.slot, s.role, s.system, s.packed = slot, role, system, packed
            s.backend = s.guest = s.bindings = s.catalog = None
            s.diagnostic = s.trace_freeze = s.verify_retirement = False
            s.catalog_retirement_fast = args.catalog_retirement == 'auto'
            s.memory_optimized = system == 'native'
            s.prepared = None
            s.catalog_input_path = args.prepared if system == 'native' else None
            s.snapshots = [Path(row['file']) for row in json.loads(Path(snap['disk']).read_text())['lowers'][1:]]
            sessions.append(s)
            if system == 'native':
                s.backend = Native(s.work/'active', packed, snapshot=snap['disk'], image_bytes=raw.stat().st_size,
                    binary=getattr(args,'native_binary',None), direct_io=True, cpu_affinity=args.backend_cpus)
            else:
                source = s.work/'source'
                source.mkdir()
                shutil.copyfile(snap['disk'], source/'image.json')
                s.backend = OverlayBD(s.work, raw, packed=source, binary=args.baseline,
                                      io_engine=2, cpu_affinity=args.backend_cpus)
            backend_ready=time.perf_counter_ns()
            s.guest = Guest(s.work/'vm', s.backend.device, profile=args.profile,
                script='native_checkpoint_guest.py', shared_device=system == 'native',
                reporting=True, deferred=True, root_snapshot=Path(snap['root']), external_sources=True,
                reporting_order=args.reporting_order, file_thp=args.file_thp,
                aperture_bytes=args.aperture_bytes, expedited_rcu=True,
                qemu_path=getattr(args,'qemu_path',None), kernel_path=getattr(args,'kernel_path',None),
                prefault_fd=getattr(args,'prefault_fd',None), vcpu_cpus=cpu_partitions[slot],
                control_cpus=args.control_cpus)
            s.guest.active_descriptors = system == 'native'
            s.guest.memory_writeback = args.ram_writeback == 'on'
            s.guest.prefault_group = group
            s.guest.prefault_preparation = future
            setup = time.perf_counter_ns()
            value = restore_memory(s.guest, record)
            restored = time.perf_counter_ns()
            control_restore = {}
            if system == 'native':
                registration=s.call('catalog-registration')
                queried=time.perf_counter_ns()
                value['registration_validation'] = validate_registration(record['hot_ranges'],registration)
                validated = time.perf_counter_ns()
                s.bindings = NativeBindings(s.backend, s.guest)
                s.bindings.manager._refresh()
                bound = time.perf_counter_ns()
                s.catalog = (catalog_template.fork(s.bindings) if catalog_template else
                             NativeCatalog.restore_prepared_state(s.bindings, snap['catalog']['path']))
                s.prepared = getattr(s.catalog.records,'base',None)
                catalog_done = time.perf_counter_ns()
                control_restore = dict(registration_ns=validated-restored,bindings_ns=bound-validated,
                    registration_query_ns=queried-restored,registration_compare_ns=validated-queried,
                    registration_query=registration.get('query'),registration_control=registration.get('_control'),
                    catalog_ns=catalog_done-bound,template_reused=catalog_template is not None,
                    catalog_profile=getattr(s.catalog,'restore_metrics',None))
            thaw_started = time.perf_counter_ns()
            s.call('thaw')
            end = time.perf_counter_ns()
            control_restore['thaw_ns'] = end-thaw_started
            return s, dict(slot=slot, role=role, start_ns=start, end_ns=end,
                           setup_ns=setup-start, ready_ns=end-start, restore=value,control_restore=control_restore,
                           setup_profile=dict(backend_ns=backend_ready-start,guest_ns=setup-backend_ready,
                               backend=getattr(s.backend,'creation_profile',{}),
                               guest=getattr(s.guest,'creation_profile',{})))
        startup_probe=None
        startup_trace=None
        try:
            if getattr(args,'checkpoint_diagnostic',False):
                from backend_startup_probe import BackendStartupProbe
                startup_probe=BackendStartupProbe(output,label+'-'+snap['name'])
            with ThreadPoolExecutor(max_workers=len(roles)+1) as pool:
                if owner == 'parent' and group.fd is not None:
                    future = pool.submit(prepare_parent)
                children = list(pool.map(restore, enumerate(roles)))
            preparation = group.report() if group else None
        finally:
            try:
                startup_trace=startup_probe.close() if startup_probe else None
            finally:
                if group:
                    group.close()
                if catalog_template:
                    catalog_template.records.close()
        end = time.perf_counter_ns()
        entry = dict(snapshot=snap['name'], roles=roles, start_ns=begin, end_ns=end,
                     wall_ns=end-begin, source_owner=owner, source_preparation=source_result,
                     backend_startup_trace=startup_trace,
                     catalog_preparation=catalog_preparation,
                     shared_preparation=preparation, children=[row for _,row in children])
        restores.append(entry)
        mark('restored-'+snap['name'])
        return [s for s,_ in children]

    window_profile = None
    try:
        result['cold_body'] = cold_fixture(packed)
        result['cold_manifest'] = cold_file(args.prepared) if system == 'native' else None
        mark('execution-start')
        result['start_ns'] = time.perf_counter_ns()
        import native_catalog
        BLOCK_INDEX_ENABLED=getattr(native_catalog,'BLOCK_INDEX_ENABLED',False)
        if system == 'native' and not BLOCK_INDEX_ENABLED:
            prepared = PreparedCatalog(args.prepared, policy(args), raw.stat().st_size)
        result['manifest_load_ns']=time.perf_counter_ns()-result['start_ns']
        if getattr(args, 'cpu_profile', False) or getattr(args, 'checkpoint_diagnostic', False):
            from window_profile import WindowProfile
            window_profile = WindowProfile(output/(label+'-window-profile'))
        if strategy == 'grpo':
            with ThreadPoolExecutor(max_workers=len(selected_roles)) as pool:
                roots = list(pool.map(lambda row:create(*row), enumerate(selected_roles)))
            mark('roots-ready')
            profiling = getattr(args, 'cpu_profile', False)
            if profiling:
                from cpu_profile import CPUProfile
                with ThreadPoolExecutor(max_workers=len(roots)) as pool:
                    list(pool.map(lambda s:s.call('cpu-profile',enabled=True,
                        hardware_counters=getattr(args,'cpu_counters',False)),roots))
                host_profile = CPUProfile(output/(label+'-host-perf'), host=True,
                    pids=[row['pid'] for row in processes(roots)],
                    hardware_counters=getattr(args,'cpu_counters',False))
            try:
                with ThreadPoolExecutor(max_workers=len(selected_roles)) as pool:
                    list(pool.map(lambda row:execute(row[0], paths[row[1]], row[1]), zip(roots, selected_roles)))
            finally:
                if profiling:
                    save(output/(label+'-host-profile.json'),host_profile.close())
                    with ThreadPoolExecutor(max_workers=len(roots)) as pool:
                        profiles=list(pool.map(lambda s:s.call('cpu-profile',enabled=False),roots))
                    for s, profile in zip(roots,profiles):
                        save(output/(label+'-'+s.role+'-guest-profile.json'),profile)
            leaves.update(zip(selected_roles, roots))
        else:
            parent = create(0, 'backbone')
            mark('roots-ready')
            if strategy == 'bpo':
                execute(parent, paths['backbone'][:2], 'backbone')
                early = checkpoint(parent, 'early')
                execute(parent, paths['backbone'][2:4], 'backbone')
                late = checkpoint(parent, 'late')
                execute(parent, paths['backbone'][4:], 'backbone')
                early_children = restore_group(parent, early, [r for r in selected_roles if r.startswith('early')])
                late_children = restore_group(parent, late, [r for r in selected_roles if r.startswith('late')])
                children = early_children+late_children
                mark('suffix-start')
                with ThreadPoolExecutor(max_workers=len(selected_roles)-1) as pool:
                    list(pool.map(lambda row:execute(row[0], paths[row[1]][2 if row[1].startswith('early') else 4:], row[1]), zip(children, selected_roles[1:])))
                leaves.update(zip(selected_roles, [parent,*children]))
            else:
                def walk(s, roles, offset):
                    role = 'backbone' if 'backbone' in roles else roles[0]
                    common, offset, groups = split_prefix(paths, roles, offset)
                    execute(s, common, role)
                    if not groups:
                        leaves[role] = s
                        return
                    snap = checkpoint(s, f'{role}-{offset}')
                    children = restore_group(s, snap, [group[0] for group in groups[1:]])
                    jobs = list(zip([s,*children], groups))
                    if strategy == 'tvcache-parallel':
                        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
                            list(pool.map(lambda job:walk(job[0],job[1],offset), jobs))
                    else:
                        for child, group in jobs:
                            walk(child, group, offset)
                walk(parent, selected_roles, 0)
        result['end_ns'] = time.perf_counter_ns()
        mark('execution-complete')
        if window_profile is not None:
            profile, window_profile = window_profile, None
            save(output/(label+'-window-profile.json'), profile.close())
        if getattr(args,'read_reuse_probe',False):
            from cpu_profile import kvm_counters
            s=sessions[0]
            files=[r['file'] for r in json.loads(args.manifest.read_text())['files']
                if 4096<=r['size']<=65536 and r['file'].startswith(
                    'testbed/sphinx/' if task=='sphinx-7590' else 'testbed/xarray/core/')
                and r['file'].endswith('.py')][:64]
            probe=dict(open=s.call('read-reuse-probe',action='open',files=files),files=files)
            try:
                if system=='native':s.guest.vm.qmp.execute('x-idax-drop-mappings')
                for name,repetitions in [('cold_ept',1),('warm',256)]:
                    before=kvm_counters()
                    value=s.call('read-reuse-probe',action='read',repetitions=repetitions)
                    after=kvm_counters()
                    probe[name]=dict(guest=value,kvm={k:v-before[k] for k,v in after.items() if k in before})
            finally:s.call('read-reuse-probe',action='close')
            save(output/(label+'-read-reuse.json'),probe)
        assert len(actions) == result['expected']['actions']
        assert len(segment_rows) == result['expected']['segments']
        assert len(snapshots) == result['expected']['saves']
        assert sum(len(g['children']) for g in restores) == result['expected']['restores']
        assert set(leaves) == set(selected_roles) and len(sessions) == len(selected_roles)
        if system == 'native':
            from source_cache import SourceCache
            cache = SourceCache(sessions, False)
            result['source_reclaim'] = cache.reclaim('rollout-complete')
        result['controller_reclaim'] = trim_controller()
        time.sleep(3)
        guest = [s.call('observe', file=SOURCES[task]) for s in sorted(sessions,key=lambda s:s.slot)]
        backing = {str(p) for p in [packed/'base.data', packed/'base.index', args.prepared,
                   *work.rglob('*.data'), *work.rglob('*.index'), *work.rglob('*.nodes'),
                   *packed.parent.glob('*.nodes'),*work.rglob('*.qcow2'),
                   *work.rglob('*.state')] if p.is_file()}
        request = work/'pfns.json'
        if os.environ.get('IDAX_BLOCK_ROOT'):
            index=json.loads(Path(os.environ['IDAX_BLOCK_ROOT']).read_text())
            backing.update(r['path'] for r in index['nodes'] if r)
        cache_requests = []
        if getattr(args, 'cache_pages', False):
            from agent_cache_observer import requests
            cache_requests = requests(sessions)
            save(output/f'{label}-cache-pages.json', cache_requests)
        save(request, dict(processes=processes(sessions), backing=sorted(backing),
                           controller_pid=os.getpid(), backing_roots=[str(work)],
                           compare_source_offsets='all_pairs', guest_cache=cache_requests))
        measured = run('sh','-c','echo $$ > /sys/fs/cgroup/cgroup.procs; exec python3 "$@"',
            'observer',ROOT/'performance/scripts/memory.py',request,capture_output=True,text=True)
        memory = json.loads(measured.stdout)
        memory['guest'] = guest
        assert memory['partition_sum_bytes'] == memory['expanded_physical_union_bytes']
        if system == 'native':
            for row in memory['source_offset_comparison']:
                assert row['different_pfn_bytes'] == 0, row
        result['memory'] = memory
        if system == 'native':
            result['lightweight']=[dict(slot=s.slot,stats=s.call('catalog-lightweight-stats'))
                for s in sessions if any(s.guest.lightweight_features.get(k,False)
                    for k in ('compact_windows','short_read'))]
            result['resident_reads']=[dict(slot=s.slot,stats=s.backend.call('resident-metrics'))
                for s in sessions if s.guest.lightweight_features.get('resident_reads',False)]
        if args.detail_cache:
            if system != 'native':
                raise ValueError('RL cache census currently requires IDAX')
            baseline = {r['ino']: r for r in json.loads(args.manifest.read_text())['files']}
            census_rows = []
            for s in sorted(sessions, key=lambda s:s.slot):
                census = s.call('agent-cache-census')
                for row in census['files']:
                    if row['scope'] != 'task':
                        continue
                    old = baseline.get(row['ino'])
                    row['unchanged_from_base'] = bool(old and all(row[k] == old[k]
                        for k in ('generation','size','mtime_ns','ctime_ns')))
                    row['trained'] = (row['ino'],row['generation']) in s.catalog.trained_inodes
                    row['policy_eligible'] = s.catalog.should_share(row)
                    current = s.catalog.records.get(row['ino'])
                    row['catalog_extents'] = current['extents'] if current and current['generation'] == row['generation'] else []
                name = f'{label}-cache-{s.slot}.json'
                save(output/name, census)
                census_rows.append(dict(slot=s.slot, role=s.role, artifact=name))
            result['cache_census'] = dict(after_primary_measurement=True, instances=census_rows)
        result['leaves'] = {}
        for role in selected_roles:
            s = leaves[role]
            files = s.call('agent-files')
            artifact = f'{label}-{role}-files.json'
            save(output/artifact, files)
            result['leaves'][role] = dict(slot=s.slot, artifact=artifact, verification=s.call('agent-verify',files=files))
        result['data_fds'] = [dict(slot=s.slot, files=direct_fds(s)) for s in sessions]
        result['launches'] = launch_records(sessions)
        save(output/f'{label}-partial.json', result)
        for s in sessions:
            s.call('agent-teardown')
        result['stopped'] = [s.stop() for s in sessions]
        if monitor.error:
            raise RuntimeError(monitor.error)
        save(output/f'{label}.json', result)
    except BaseException as error:
        save(output/f'{label}-failure.json', dict(error=repr(error), partial=result))
        raise
    finally:
        if window_profile is not None:
            profile, window_profile = window_profile, None
            save(output/(label+'-window-profile.json'), profile.close())
        if cache:
            cache.close()
        shutil.copyfile(work/'trend.jsonl', output/f'{label}-trend.jsonl')
        try:
            close_runtime(work,output,label,[s.guest for s in sessions if s.guest],
                          [s.backend for s in sessions if s.backend])
        finally:
            for s in sessions:
                if getattr(s,'catalog',None):
                    s.catalog.records.close()
                if getattr(s,'prepared',None) and s.prepared is not prepared:
                    s.prepared.close()
            if prepared:
                prepared.close()
            open_fds = []
            for fd in Path('/proc/self/fd').iterdir():
                try:
                    target = os.readlink(fd)
                    if target.endswith('.prepared'):
                        open_fds.append(target)
                except FileNotFoundError:
                    pass
            save(output/f'{label}-catalog-cleanup.json', dict(open_artifact_fds=open_fds))
            save(output/f'{label}-cgroup.json', monitor.close())
    return result
