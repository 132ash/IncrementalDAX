"""Recompute the four-way measurements from the archived, offline receipts."""
import argparse
from collections import Counter
import csv
import json
from math import isclose, isfinite
from pathlib import Path

from IDAX_sandbox.scripts.build_manifest import build_identity, provenance
from evaluation.rollout.backends import DROP, IDAX, STATIC, UPSTREAM, VARIANTS, get_profile
from evaluation.rollout.capture_report import compare_event, fields, key
from evaluation.rollout.comparison import ABLATION_PAIRS, live_receipt, paired_rows
from evaluation.rollout.dag_report import CHECKPOINT_PAUSE_NS, OPS, PATHS, coverage, operation_seconds
from evaluation.rollout.events import check, identity, number
from evaluation.rollout.matrix import campaign_workload, validate_receipt
from evaluation.rollout.runtime import load_asb_runtime
from evaluation.rollout.replay import physical_events
from .hf_cases import image_key
from evaluation.rollout.vm.dax_evidence import validate_dax
from evaluation.rollout.vm.evidence import checked_body_io
from evaluation.rollout.vm.damon import STATIC_ARGS, audit_damon, boot_args
from evaluation.rollout.vm.root_io import audit_root_io
from evaluation.rollout.vm.flush_audit import observed as flush_observed
from evaluation.rollout.vm.guest_drop import validate_drop
from .plan import ARTIFACTS, frozen, schedule

START_PHASES = ('offline', 'uname', 'mkdir', 'uploads', 'files', 'capabilities', 'shell',
                'guest_monitor', 'envd', 'devices')
TOTALS = dict(verified=288, completed=288, starts=144, snapshots=96, forks=144, tools=3920, guest_drops=24)


def validate_transfer(config, action, evidence):
    """Validate receipts for the retired input experiment without loading guest tools."""
    check(action in ("inspect", "config", "acquire"), "unknown archived HF action")
    files = [f for f in config["files"] if action != "config" or f["destination"].endswith(".json")]
    size = 0 if action == "inspect" else sum(item["bytes"] for item in files)
    check(isinstance(evidence, dict) and evidence.keys() == {
        "action", "input", "bytes", "elapsed_ns", "source", "copy"
    } and evidence["action"] == action and evidence["input"] == config["input"]
          and type(evidence["bytes"]) is int and evidence["bytes"] == size
          and type(evidence["elapsed_ns"]) is int and evidence["elapsed_ns"] > 0,
          "invalid HF transfer receipt")
    for name, required in (("source", config["input"] == "image"), ("copy", action == "acquire")):
        f = evidence[name]
        if required:
            check(isinstance(f, dict) and f.keys() == {"inode", "mode"}
                  and type(f["inode"]) is int and 0 < f["inode"] < 2**64
                  and type(f["mode"]) is int and f["mode"] == 0o100444, "invalid HF weight file identity")
        else:
            check(f is None, "unexpected HF weight file")
    if evidence["source"] and evidence["copy"]:
        check(evidence["source"] != evidence["copy"], "HF model reused its image source inode")


def _read(path):
    return json.loads(path.read_bytes())


def _audit_image(directory, r, meta, manifest):
    """Check every immutable hardlink against preparation, including before mincore deduplication."""
    load_asb_runtime()
    from prepared_image_cache import IDENTITY, VERSION, conversion_backend
    from zero_residency import audit_zero_residency

    profile = get_profile(r['backend'], a_direct_io=r['a_direct_io'], fair=r.get('fair', False))
    build = manifest['builds'][profile['build_flavor']]
    prepared = manifest['prepared'][image_key(meta)][r['backend']]
    installed = _read(directory / 'prepared-cache.json')
    spec = prepared['spec']
    if manifest.get('fair'):
        check(spec['fair'] is True and spec['boot_args'] == boot_args(meta['resources']['memory_mib'])
              and spec['runtime_upper_mode'] == 'hybridLogStructured'
              and spec['upper_direct_io'] is spec['body_direct_io'] is True, 'wrong fair image settings')
    check(installed['root'] == prepared['root'] and installed['spec'] == spec and installed['image_cache_reused']
          and spec['version'] == VERSION and spec['backend'] == conversion_backend(profile)
          and spec['conversion_env'] == profile['env']
          and all(spec[k] == profile[k] for k in ('storage_mode', 'lower_direct_io', 'damon'))
          and len(spec['images']) == 1 and spec['images'][0].endswith('@' + meta['image']['digest']),
          'wrong image, backend or conversion parameters')
    check(build['build_flavor'] == r['build_flavor'] and build['build_id'] == r['build_id'] == spec['build_id']
          and build['expected_release_prefix'] == r['guest_kernel_release']
          and build['artifacts']['kernel']['sha256'] == r['guest_kernel_sha256'] == spec['guest_kernel_sha256']
          and build['tools_version'] == spec['tools_version'], 'wrong build or guest')
    # These paths describe the measured machine. Do not resolve them on the reporting host.
    home = Path(r['evidence']['cli']).parents[2]
    artifacts = build['artifacts']
    paths = {k: str(home / v['path']) for k, v in artifacts.items()}
    binaries = {paths[k]: {f: v[f] for f in IDENTITY} for k, v in artifacts.items()}
    check(binaries == spec['binaries'] and installed['external'] == [
        dict(kind=k, path=paths[k], sha256=artifacts[k]['sha256'], **binaries[paths[k]])
        for k in ('kernel', 'tools')], 'different build artifacts')
    check(len(installed['files']) == len(prepared['files']), 'different prepared image inventory')
    for src, dest in zip(prepared['files'], installed['files']):
        check(Path(dest['path']) == Path(r['runtime']) / src['path']
              and dest['shared'] is (not src['metadata'])
              and (not dest['shared'] or all(dest[k] == src[k] for k in IDENTITY)),
              'different installed file or inode')
    receipt = audit_zero_residency(directory, r)
    check(max(x['evicted_ns'] for x in receipt['files']) <= min(x['checked_ns'] for x in receipt['files']),
          'residency measured before eviction completed')
    if profile['storage_mode'] == 'idax':
        base, = [x for x in receipt['files'] if Path(x['path']).name == 'base.data']
        check(all(e['dax']['capture']['sources'][0]['identity'] == [base['device'], base['inode']]
                  for e in physical_events(r['events']) if e['kind'] in ('SNAPSHOT', 'FORK')),
              'checkpoint base does not match the evicted image')
    return receipt, paths, build


def _audit_machine(r, paths, build, resources, *, hf=None, expected_vms=None, require_ram=False):
    evidence = r['evidence']
    profile = r['backend_profile']
    native = profile['storage_mode'] == 'idax'
    services = evidence['services']
    boot = 'console=ttyS0 reboot=k panic=1 pci=off mitigations=off init=/init ' + profile['boot_args_append']
    if r.get('fair'):
        boot = boot_args(resources['memory_mib'])
        policy = evidence['service_policy']
        overlay = dict(runtime_upper_mode='hybridLogStructured', download_enable=False)
        overlay['body_direct_io' if native else 'upper_direct_io'] = True
        memory = dict(track_dirty_pages=True, background_download=dict(enable=False))
        if native:
            memory['compression_enabled'] = False
        check(policy['p2p'] == dict(enabled=False) and policy['memory_snapshot'] == memory
              and policy['overlaybd'] == overlay and (native or (
                  policy['resolver'] == dict(publish_pulled_images=False)
                  and policy['snapshot'] == dict(repository_backend='posix_fs', p2p_enabled=False,
                                                  publish_compression=dict(enabled=False)))),
              'unexpected service storage or download settings')
        audit_root_io(r, require_ram=require_ram or bool(hf))
        audit_damon(r)
        check(evidence['pool']['network'] == dict(enabled=False, maintenance_enabled=False, startup_prewarm=False),
              'network pool enabled')
    check(evidence['boot_args'] == boot and all(
        evidence['pool'][k] == dict(enabled=False, startup_prewarm=False) for k in ('firecracker', 'block')),
        'unexpected boot flags, VM pool or block prewarm')
    check(evidence['cli'] == paths['aenv'] and evidence['cli_observed'] is True
          and all(services[k]['executable'] == paths[k] for k in ('server', 'uvm-ublk-daemon'))
          and r['requested'] == dict(profile, allow_internet_access=False)
          and r['effective']['allow_internet_access'] is False
          and r['effective']['storage_mode'] == profile['storage_mode'], 'wrong runtime or offline policy')
    if native:
        flush, = evidence['flush_audits']
        check(flush_observed(flush) and flush['build_id'] == build['build_id'] and flush['backend'] == r['backend'],
              'missing durable flush readback')
    else:
        check(services['uvm-ublk-daemon']['root_io_engine'] == (2 if profile['lower_direct_io'] else 0),
              'unexpected upstream I/O engine')
    roots = {e['sandbox_id'] for e in r['events'] if e['kind'] == 'START'}
    sandboxes = roots | {e['sandbox_id'] for e in physical_events(r['events']) if e['kind'] == 'FORK'}
    ksm = r['vmm_ksm_states']
    vms = evidence['vms']
    if expected_vms is None:
        expected_vms = PATHS + (3 if hf and r['parent_policy'] == 'restore' else 0)
    check({x['sandbox_id'] for x in ksm} == sandboxes and len(sandboxes) == len(ksm) == len(vms) == expected_vms
          and {(x['sandbox_id'], x['pid']) for x in ksm} == {(x['sandbox_id'], x['pid']) for x in vms}
          and all(x['ksm_merge_any'] == x['ksm_mergeable'] == 'no' for x in ksm), 'wrong VMMs or KSM')
    for vm in vms:
        if hf and hf['input'] == 'stream':
            stream = vm['hf_stream']
            check(stream['endpoint'] == hf['mirror'] == 'http://169.254.0.22:18080' and stream['closed'] is True
                  and stream['netns'] > 0 and stream['source'] == 'locked-https',
                  'missing private HF stream listener or cleanup')
        else:
            check('hf_stream' not in vm, 'unexpected HF stream access')
        io = checked_body_io(vm['body_io_fds'], profile)
        check(vm['cold'] is (vm['sandbox_id'] in roots)
              and fields(vm, 'vcpu memory_mib') == resources
              and (r.get('fair') or (vm['boot_args'].startswith(boot + ' ip=') and ' ' not in vm['boot_args'][len(boot)+1:])),
              'unexpected VM launch, resources or boot flags')
        check(vm['backing'] == profile['storage_mode'] and vm['broker'] is native
              and vm['tools'] == paths['tools'] and (vm['kernel'] == paths['kernel']
                                                     or (not vm['cold'] and vm['kernel'] == 'inherited'))
              and (not native or vm['vmm_cache'] == 'Writeback')
              and all(vm[k] is v for k, v in io.items()), 'wrong backing, kernel, tools, or I/O evidence')
    guests = r['guest_capabilities']
    check({g['sandbox_id'] for g in guests} == roots and len(guests) == len(roots)
          and all(g['guest_kernel_release'] == r['guest_kernel_release'] and g['envd_version'] == build['envd_version']
                  and g['has_damon_reclaim'] and g['damon_enabled'] == ('Y' if profile['damon'] else 'N')
                  and (g['kdamond_pid'] > 0) is profile['damon'] for g in guests), 'wrong guest capabilities')


def _peak_sample(rows, result):
    """Explain the largest sampled current without replacing the kernel high-water mark."""
    line, sample = max(enumerate(rows, 1), key=lambda pair: pair[1]['memory_current'])
    at = sample['monotonic_ns'] - result['rollout_start_monotonic_ns']
    stat = sample['memory_stat']
    active = '|'.join(f"{e['kind']}:{e['event_id']}" for e in result['events']
                      if e['start_ns'] <= at < e['end_ns'])
    return dict(sample_line=line, sample_elapsed_s=at / 1e9, sample_events=active,
                sample_current_gib=sample['memory_current'] / 2**30,
                **{'sample_' + k + '_gib': stat[k] / 2**30
                   for k in ('anon', 'file', 'kernel', 'shmem', 'file_mapped')})


def _audit_monitor(directory, r, checked_ns):
    """Re-integrate memory.current and independently recover memory.peak from the raw series."""
    summary = _read(directory / 'monitor/host-summary.json')
    summary['host_monitor_samples'] = summary.pop('samples')
    check(all(r[k] == v for k, v in summary.items()) and r['interval_seconds'] == .1, 'wrong light monitor summary')
    with (directory / 'monitor/host-timeseries.jsonl').open() as stream:
        rows = list(map(json.loads, stream))
    start = r['rollout_start_monotonic_ns']
    check(len(rows) == r['host_monitor_samples'] >= 2
          and rows[0]['boundary'] == 'start' and rows[-1]['boundary'] == 'end'
          and checked_ns <= rows[0]['monotonic_ns'] <= start < start + r['elapsed_ns'] <= rows[-1]['monotonic_ns'],
          'monitor does not bracket replay after eviction')
    area = 0
    for before, after in zip(rows, rows[1:]):
        delta = after['monotonic_ns'] - before['monotonic_ns']
        check(delta > 0 and min(before['memory_current'], after['memory_current']) >= 0, 'invalid memory sample')
        area += (before['memory_current'] + after['memory_current']) * delta
    check(max(x['memory_peak'] for x in rows) == r['memory_peak_bytes'] > 0
          and max(x['memory_stat']['anon'] for x in rows) == r['anon_peak_bytes']
          and isclose(area / 2e9 / 2**30, r['memory_gib_seconds'], rel_tol=1e-12)
          and r['memory_gib_seconds'] > 0, 'wrong cgroup memory peak or integral')
    cpu = rows[-1]['cpu']['cgroup']['usage_usec'] - rows[0]['cpu']['cgroup']['usage_usec']
    check(cpu == r['host_total_cpu']['usage_usec'] > 0 and not any(x['cpu']['ksmd_requested'] for x in rows),
          'CPU total differs from the monitored cgroup')
    for k in ('rbytes', 'wbytes'):
        check(rows[-1]['io_stat'][k] - rows[0]['io_stat'].get(k, 0) == r['io_delta'][k] >= 0,
              'I/O delta differs from monitor')
    return _peak_sample(rows, r) if r.get('fair') else {}


def _audit_links(r, frozen_events):
    """Bind each fork, nested save, and release to its frozen parent and actual sandbox."""
    vms, snapshots, retired, released = {}, {}, {}, {}
    births, exits = {}, {}
    pids = {v['sandbox_id']: v['pid'] for v in r['vmm_ksm_states']}
    origin = r['rollout_start_monotonic_ns']
    for event, row in zip(frozen_events, r['events'], strict=True):
        p, kind, branch = event['payload'], row['kind'], key(row)
        if kind in ('START', 'FORK'):
            check(branch not in vms and row['sandbox_id'] in pids, 'unexpected sandbox')
            vms[branch] = row
            births[row['sandbox_id']] = row
        if kind in ('SNAPSHOT', 'RETIRE'):
            check(row['sandbox_id'] == vms[branch]['sandbox_id'], 'wrong checkpoint or retire owner')
        if kind == 'RETIRE':
            retired[branch] = row
            exits[row['sandbox_id']] = row
        if kind == 'SNAPSHOT' and 'parent_restore' in row:
            enter, leave = row['parent_restore'], row['parent_retire']
            check(enter['sandbox_id'] not in births and enter['sandbox_id'] in pids
                  and leave['sandbox_id'] == row['sandbox_id']
                  and origin + leave['start_ns'] >= row['create_start_ns'] + row['create_ns'] + row['checkpoint_pause_ns'],
                  'parent replacement lost old VM or overlapped snapshot')
            exits[leave['sandbox_id']] = leave
            births[enter['sandbox_id']] = vms[branch] = enter
        if kind in ('SNAPSHOT', 'FORK', 'RELEASE'):
            cid = p['checkpoint_id']
            check(cid == row['checkpoint_id'] and row['snapshot_id'], 'wrong checkpoint ID')
            if kind == 'SNAPSHOT':
                check(cid not in snapshots and row['create_ns'] > 0
                      and origin + row['start_ns'] <= row['create_start_ns']
                      and row['create_start_ns'] + row['create_ns'] + row['checkpoint_pause_ns']
                      <= origin + row['end_ns'], 'duplicate or mistimed snapshot')
                snapshots[cid] = row
            else:
                snap = snapshots[cid]
                check(snap['snapshot_id'] == row['snapshot_id'] and cid not in released,
                      'wrong or already released snapshot')
                if kind == 'FORK':
                    check((snap['branch_id'], snap['turn_id']) == (p['parent_branch_id'], p['parent_turn_id'])
                          == (row['parent_branch_id'], row['parent_turn_id']), 'wrong restore parent')
                else:
                    released[cid] = row
        if kind == 'SNAPSHOT' and r['backend'] == DROP:
            validate_drop(row, fair=r.get('fair', False))
            drop = row['guest_drop']
            check(drop['service_pid'] == r['evidence']['services']['server']['pid']
                  and drop['firecracker_pid'] == pids[row['sandbox_id']]
                  and drop['kernel'] == r['guest_kernel_release']
                  and origin + row['start_ns'] <= drop['rpc_start_ns'], 'wrong control RPC owner or interval')
        else:
            check('guest_drop' not in row, 'unexpected guest cleanup')
    check(len({x['snapshot_id'] for x in snapshots.values()}) == len(snapshots)
          and snapshots.keys() == released.keys() and vms.keys() == retired.keys(), 'unreleased VM or checkpoint')
    check(births.keys() == exits.keys() == pids.keys(), 'missing VM lifetime')
    if r.get('parent_policy') == 'restore':
        check({life['sandbox_id'] for life in r['vm_lifetimes']} == pids.keys(), 'wrong replacement lifetime')
    for life in r['vm_lifetimes']:
        branch = key(life)
        vm = life.get('sandbox_id', vms[branch]['sandbox_id'])
        birth, end = births[vm], exits[vm]
        check(branch == key(birth) == key(end), 'mismatched physical branch')
        check(life['start_ns'] == birth['start_ns'] + birth['vm_queue_ns']
              and end['start_ns'] <= life['end_ns'] <= end['end_ns'], 'wrong VM lifetime')
    for life in r['snapshot_lifetimes']:
        snap, end = snapshots[life['checkpoint_id']], released[life['checkpoint_id']]
        check(snap['create_start_ns'] + snap['create_ns'] <= origin + life['start_ns'] <= origin + snap['end_ns']
              and end['start_ns'] <= life['end_ns'] <= end['end_ns'], 'wrong checkpoint lifetime')


def _audit_graph(r, events):
    rows = {e['event_id']: e for e in r['events']}
    terminals = {key(t): t for t in r['terminal']}
    tools = {t['event_id']: t for t in r['tools']}
    check(len(tools) == len(r['tools']) == r['returned_tools'], 'wrong executed tool count')
    allocation = {'cold-grpo': 'START', 'bpo': 'FORK'}.get(r['mode'])
    if allocation:
        parallel = [e for e in r['events'] if e['kind'] == allocation]
        check(max(e['start_ns'] + e['vm_queue_ns'] for e in parallel) < min(e['end_ns'] for e in parallel),
              'expected concurrent cold starts or BPO restores')
    changes = []
    for e, row in zip(events, r['events'], strict=True):
        kind, eid = e['kind'], e['event_id']
        check(all(e[k] == row[k] for k in ('event_id', 'kind', 'group_id', 'branch_id', 'turn_id'))
              and row['status'] == 'PASS' and 0 <= row['start_ns'] <= row['end_ns'] <= r['elapsed_ns']
              and row['elapsed_ns'] == row['end_ns'] - row['start_ns']
              and all(rows[dep]['end_ns'] <= row['start_ns'] for dep in e['after']),
              'wrong event or broken dependency ' + eid)
        if kind == 'ARRIVE':
            arrival = e['payload']['arrival_ns'] + number(row['arrival_lag_ns'], 'arrival lag')
            check(row['start_ns'] <= arrival <= row['end_ns'], 'different group arrival ' + eid)
        # Each path is graded again. A genuine task failure counts even if sampling succeeded.
        if kind == 'VERIFY':
            verifier = row['verifier']
            check(verifier['exit_code'] >= 0 and verifier['exit_code'] not in (124, 126, 127)
                  and not verifier['timed_out']
                  and row['reward_matches_capture'] is (row['task_reward'] == e['payload']['task_reward'])
                  and row['task_reward'] == int(verifier['exit_code'] == 0) == terminals[key(e)]['task_reward'],
                  'missing or inconsistent verifier')
            continue
        # A pruned candidate or the saved winner of a search level has no verifier.
        diff = compare_event(e, row, terminals.get(key(e), {}), 'zero', tool_check='execution')
        check(diff['status'] == 'PASS', 'different frozen result ' + eid)
        if kind == 'TOOL':
            t = tools[eid]
            check(t['cache_hit'] is False and not diff['cache_hit'] and diff['execution_match']
                  and all(t['result'][k] == v for k, v in row['observed'].items())
                  and row['strict_match'] is diff['strict_match']
                  and (diff['strict_match'] or not e['payload'].get('oracle_shared')),
                  'wrong execution, cached tool or shared feedback change ' + eid)
            if not diff['strict_match']:
                changes.append(eid)
    check(changes == r['different_tool_ids'], 'unreported private feedback changes')
    _audit_links(r, events)


def _seconds(rows, name):
    return sum(number(r[name], name) for r in rows) / 1e9


def _chain(r, events):
    """Trace the latest finishing predecessor of each event back from the measured finish.

    This partitions the observed wall time. It does not predict the effect of
    accelerating one operation, which may move a concurrent path onto the chain.
    """
    if r.get('parent_policy') == 'restore':
        from evaluation.rollout.replay.parent import restore_schedule
        events = list(restore_schedule(events, r.get('mode', 'oracle-tvcache')))
    after = {e['event_id']: e['after'] for e in events}
    rows = {e['event_id']: e for e in physical_events(r['events']) if e['event_id'] in after}

    def latest(ids):
        return max((rows[i] for i in ids), key=lambda e: e['end_ns'], default=None)

    totals = Counter()
    row = latest(rows)
    while row is not None:
        if row['kind'] in OPS:
            pause = row.get('checkpoint_pause_ns', 0)
            # The old VM exits inside the logical save. Its replacement has
            # its own dependency, while this exit has no standalone DAG node.
            retirement = row.get('parent_retire', {}).get('elapsed_ns', 0)
            totals[row['kind']] += row['elapsed_ns'] - pause - retirement
            totals['RETIRE'] += retirement
            totals['pause'] += pause
        row = latest(after[row['event_id']])
    totals['other'] = r['elapsed_ns'] - sum(totals.values())
    check(totals['other'] >= 0, 'overlapping measured dependency chain')
    return {'chain_' + k.lower() + '_s': totals[k] / 1e9 for k in (*OPS, 'pause', 'other')}


def _first_fork_tools(events, vms, required, *, allow_early_stop=False):
    """The root drive measures all VM activity over a tool window, excluding RAM devices."""
    disks = {vm['sandbox_id']: vm['diskseq'] for vm in vms}
    waiting, first = {}, []
    for e in events:
        if e['kind'] == 'FORK':
            waiting[key(e)] = disks[e['sandbox_id']]
        elif allow_early_stop and e['kind'] == 'TERMINAL':
            waiting.pop(key(e), None)
        if e['kind'] != 'TOOL' or key(e) not in waiting:
            check('root_io_before' not in e and 'root_io_after' not in e, 'unexpected root I/O readback')
            continue
        disk = waiting.pop(key(e))
        first.append(e)
        if not required and 'root_io_before' not in e and 'root_io_after' not in e:
            continue
        check('root_io_before' in e and 'root_io_after' in e, 'missing root I/O readback')
        before, after = e['root_io_before'], e['root_io_after']
        check(disk == before['diskseq'] == after['diskseq'] and all(
            number(after[k], k) >= number(before[k], k) for k in ('read_sectors', 'write_sectors')),
            'root device changed or counters reversed')
    check(not waiting, 'missing first command on a restored path')
    result = dict(first_fork_tool_sum_s=_seconds(first, 'elapsed_ns'), first_fork_tools=len(first))
    for op in ('read', 'write'):
        k = op + '_sectors'
        result['first_fork_' + op + '_bytes'] = (sum(
            (t['root_io_after'][k] - t['root_io_before'][k]) * 512 for t in first)
            if all('root_io_before' in t for t in first) else None)
    return result


def _breakdown(r, meta, require_io, *, allow_early_stop=False):
    starts = [x for x in r['lifecycle'] if x['operation'] == 'start']
    forks = [x for x in r['lifecycle'] if x['operation'] == 'fork']
    phases = [x['start_phases_ns'] for x in starts]
    snapshots = [e for e in r['events'] if e['kind'] == 'SNAPSHOT']
    drops = [e['guest_drop'] for e in snapshots if 'guest_drop' in e]
    native = [e['dax']['capture'] for e in snapshots if 'dax' in e]
    bootstrap = [f'bootstrap_{i+1}' for i in range(len(meta.get('bootstrap', [])))]
    roots = {e['sandbox_id']: e for e in r['events'] if e['kind'] == 'START'}
    check({s['sandbox_id'] for s in starts} == roots.keys(), 'missing cold launch measurements')
    for s in starts:
        detail = s['start_phases_ns']
        check(set(detail) == set(START_PHASES) | set(bootstrap) and sum(detail.values()) == s['start_prepare_ns']
              and 0 < s['start_request_ns'] <= roots[s['sandbox_id']]['elapsed_ns'] - s['start_prepare_ns'],
              'inconsistent start preparation phases')
    check(all(0 < f['restore_request_ns'] + f['reconnect_ns'] <= f['executable_ready_ns'] for f in forks),
          'invalid executable-ready duration')
    return dict(
        **{op.lower() + '_sum_s': operation_seconds(r, op) for op in OPS},
        **{k + '_sum_s': _seconds(phases, k) for k in START_PHASES},
        **{k + '_sum_s': _seconds(phases, k) if k in bootstrap else None
           for k in ('bootstrap_1', 'bootstrap_2', 'bootstrap_3')},
        bootstrap_sum_s=sum(p[k] for p in phases for k in bootstrap) / 1e9,
        start_request_sum_s=_seconds(starts, 'start_request_ns'),
        start_prepare_sum_s=_seconds(starts, 'start_prepare_ns'),
        **{k + '_sum_s': _seconds(forks, k + '_ns') for k in ('restore_request', 'reconnect', 'executable_ready')},
        **_first_fork_tools(physical_events(r['events']), r['evidence']['vms'], require_io,
                            allow_early_stop=allow_early_stop),
        create_sum_s=_seconds(snapshots, 'create_ns'), checkpoint_pauses_s=_seconds(snapshots, 'checkpoint_pause_ns'),
        guest_drops=len(drops), drop_status='PASS' if drops else 'N/A',
        sharing_evidence='未验证' if drops else '不适用',
        **{k + '_sum_s': _seconds(drops, k + '_ns') for k in ('rpc', 'sync', 'drop', 'gap')},
        **{k: sum(d[k] for d in drops) if drops else None for k in ('cached_reduction_kib', 'cached_residual_kib')},
        handoff_sum_s=_seconds(native, 'handoff_ns'), native_checkpoint_sum_s=_seconds(native, 'native_checkpoint_ns'),
        **validate_dax(physical_events(r['events']), r['backend'], fair=r.get('fair', False)))


def _audit_request(directory, case, r, meta, manifest, *, expected_rollouts=PATHS):
    """Check the frozen request, actual workload and terminal receipts for one run."""
    validate_receipt(case, r)
    check(case.get('fair', False) is manifest.get('fair', False) is r.get('fair', False), 'mixed protocol')
    if manifest.get('fair'):
        check(case['config_id'] == manifest['config_ids'][case['scenario']][case['backend']],
              'configuration differs from batch preflight')
    check(case['batch'] == manifest['batch'] and case['host_id'] == identity(manifest['host'])
          and case['campaign_identity'] == manifest['campaign_ids'][case['scenario']] == identity(meta)
          and all(case[k] == meta[k] for k in ('campaign_id', 'source', 'events_sha256', 'resources'))
          and case['rollout'] == r['mode'] == meta['strategy'] and case['workload'] == r['workload'] == meta['task_id']
          and case['monitor_profile'] == r['monitor_profile'] == 'light' and case['think_time'] == 'zero'
          and case['checkpoint_pause_ns'] == CHECKPOINT_PAUSE_NS and case['tool_check'] == 'execution'
          and case['verify'] is True and case['cache'] is False and r['cache'] is None and not case['memory_cap_gib'],
          'wrong case or campaign')
    workload = campaign_workload(meta)
    check(_read(directory / 'request.json') == dict(case=case, workload=workload, plan=dict(mode='campaign'))
          and r['workloads'] == [dict(workload['spec'], input_digest=meta['events_sha256'], trace_normalization=None)]
          and r['image'] == meta['image'] and r['input_digest'] == meta['events_sha256'], 'wrong workload')
    joined = dict(case | r, source_split=case['source'], cache_enabled=case['cache'])
    check(r['status'] == 'PASS' and r['rollout_started'] and r['expected_rollouts'] == expected_rollouts
          and live_receipt(joined), 'invalid terminal outcomes or cleanup')
    return joined


def audit_run(directory, case, result, campaign, manifest):
    """Return one row only after checking the frozen graph, independent receipts and monitor series."""
    directory = Path(directory)
    meta, events = campaign
    r = result
    joined = _audit_request(directory, case, r, meta, manifest)
    counts = coverage(joined, meta)
    cold, paths, build = _audit_image(directory, r, meta, manifest)
    hf = meta.get('hf_input')
    _audit_machine(r, paths, build, meta['resources'], hf=hf)
    extra = {}
    if hf:
        check(case['hf_input'] == hf['input'] and case['expected_restores'] == counts['physical_restores']
              and (counts['starts'], counts['checkpoints'], counts['forks']) == (1, 3, 3),
              'wrong HF replay counts or input')
        for event, row in zip(events, r['events'], strict=True):
            action = event['payload'].get('hf_action')
            if action:
                validate_transfer(hf, action, row['hf_input'])
                check(row['hf_input']['elapsed_ns'] <= row['guest_ns'] and row['strict_match'],
                      'different HF input feedback or duration')
            else:
                check('hf_input' not in row, 'unexpected HF input measurement')
            if row['kind'] == 'SNAPSHOT' and 'dax' in row:
                check('base_installed_pages' in row['dax']['capture'], 'missing handoff counters')
        extra = dict(input=hf['input'], parent=r['parent_policy'], physical_restores=r['physical_restores'])
    peak_sample = _audit_monitor(directory, r, cold['checked_ns'])
    _audit_graph(r, events)
    elapsed = r['elapsed_ns'] / 1e9
    check(isfinite(elapsed) and elapsed > 0, 'invalid wall time')
    return dict(
        **fields(case, 'batch scenario variant sequence round backend build_id config_id '
                       'host_cache_policy guest_cache_policy'),
        pair=case['round'], attempt=int(directory.name.removeprefix('attempt-')), status=r['status'], failure_reason='',
        receipt=('runs/' if hf else '') + f"{case['scenario']}/{directory.name}/result.json", **extra,
        campaign=meta['campaign_id'], events_sha256=r['events_sha256'], run_id=r['run_id'],
        image_digest=meta['image']['digest'], guest_kernel_sha256=r['guest_kernel_sha256'],
        prepared_cache_key=cold['cache_key'], image_files=len(cold['files']),
        resident_bytes=cold['resident_bytes'], before_resident_bytes=cold['before_resident_bytes'],
        check_to_start_s=(r['rollout_start_monotonic_ns'] - cold['checked_ns']) / 1e9,
        elapsed_s=elapsed, paths_per_h=PATHS * 3600 / elapsed, peak_gib=r['memory_peak_bytes'] / 2**30,
        gib_s=r['memory_gib_seconds'], anon_peak_gib=r['anon_peak_bytes'] / 2**30,
        cpu_s=r['host_total_cpu']['usage_usec'] / 1e6, read_bytes=r['io_delta']['rbytes'],
        write_bytes=r['io_delta']['wbytes'], live_peak=r['peak_live'],
        starts=counts['starts'], snapshots=counts['checkpoints'], forks=counts['forks'], tools=counts['tools'],
        saved_tools_vs_grpo=None if meta['strategy'] == 'bpo' else counts['shared_tools'],
        completed=r['completed_rollouts'], verified=r['verified_rollouts'], passed=r['successful_rollouts'],
        feedback_diffs=len(r['different_tool_ids']), model_wait_s=r['timing']['wait_actual_ns'] / 1e9,
        **peak_sample, **_breakdown(r, meta, manifest['stage'] == 'run'), **_chain(r, events))


def _manifest(root, campaigns):
    manifest = _read(root / 'inputs.json')
    check(manifest['stage'] == 'run' and manifest['batch'] == root.name and manifest['plan'] == schedule()
          and manifest['host']['hostname'] == 'cpu-15' and manifest['host']['kernel'] == '6.19.9-idax-asb-host'
          and manifest['campaign_ids'] == {k: identity(m) for k, (m, _) in campaigns.items()},
          'requires the complete formal batch and locked inputs')
    for flavor in ('upstream', 'integrated'):
        build = manifest['builds'][flavor]
        check(all(build[k] == v for k, v in provenance(flavor, fair=manifest.get('fair', False)).items()) and build_identity(build) == build['build_id'],
              'invalid locked build ' + flavor)
    for task in {m['task_id'] for m, _ in campaigns.values()}:
        p = manifest['prepared'][task]
        if manifest.get('fair'):
            memory = next(m['resources']['memory_mib'] for m, _ in campaigns.values() if m['task_id'] == task)
            bases = manifest['base_sha256'][task]
            check(manifest['damon'] == dict(t.split('=') for t in STATIC_ARGS.split())
                  and manifest['guest_args'][task] == {b: boot_args(memory) for b in VARIANTS.values()}
                  and bases[STATIC] == bases[IDAX] and set(bases[IDAX]) == {'root.nodes', 'base.data', 'base.index'}
                  and all(len(bytes.fromhex(v)) == 32 for v in bases[IDAX].values()), 'invalid fair preflight')
        check(p[UPSTREAM] == p[DROP] and p[STATIC]['root'] != p[IDAX]['root']
              and all(v['spec']['images'] == p[UPSTREAM]['spec']['images'] for v in p.values()),
              'inconsistent prepared images for ' + task)
    return manifest


def _attempts(folder, state, plan):
    """Preserve failures in the journal. A valid observation can never be superseded."""
    order = plan['round_1_order'].split('|') + plan['round_2_order'].split('|')
    cases = state['cases']
    check(state['status'] == 'PASS' and len(cases) == len(order) == 8
          and all(c['scenario'] == plan['scenario'] and c['variant'] == order[i] and c['sequence'] == i+1
                  and c['round'] == i//4 + 1 and c['backend'] == VARIANTS[order[i]]
                  for i, c in enumerate(cases)), 'incomplete or reordered matrix')
    pos, retry = 0, False
    for n, attempt in enumerate(state['attempts'], 1):
        case, r = attempt['case'], attempt['result']
        directory = folder / f'attempt-{n:04d}'
        check(pos < len(cases) and case == cases[pos] and n == attempt['attempt']
              and attempt['status'] == r['status'] and r['status'] in ('FAIL', 'PASS')
              and bool(attempt.get('retry_reason', '').strip()) is retry,
              'out of order, duplicate or unexplained retry')
        check(r == _read(directory / 'result.json'), 'matrix differs from original result')
        retry = r['status'] == 'FAIL'
        if retry:
            validate_receipt(case, r)
            failed = _read(directory / 'pre-run-backing-residency.json')
            check(failed['run_id'] == r['run_id'] and r['service_cleanup']['verified'] is True
                  and any(r.get(k) for k in ('error', 'first_difference', 'receipt_error', 'cleanup_errors')),
                  'failure missing diagnostic or cleanup evidence')
        else:
            pos += 1
        yield directory, attempt
    check(pos == len(cases), 'incomplete accepted matrix')


def _check_pairs(records):
    pairs = paired_rows(records)
    for p in pairs:
        check(p['status'] == 'PAIRED', p.get('reason', 'excluded pair'))
    axes = ('elapsed_ns', 'memory_peak_bytes', 'memory_gib_seconds')
    expected = Counter((n, scope, metric) for n in (1, 2) for scope in ABLATION_PAIRS.values() for metric in axes)
    actual = Counter((p['round'], p['scope'], p['metric']) for p in pairs if p['metric'] in axes)
    check(actual == expected, 'incomplete paired measurements')


def _totals(rows):
    totals = {k: sum(r[k] for r in rows) for k in TOTALS}
    check(len(rows) == 72 and totals == TOTALS and len({r['run_id'] for r in rows}) == len(rows)
          and len({r['batch'] for r in rows}) == 1
          and sum(r['guest_drops'] for r in rows if r['scenario'].endswith('-bpo')) == 6
          and sum(r['guest_drops'] for r in rows if r['scenario'].endswith('-tvcache')) == 18,
          'wrong batch totals or duplicate runs')
    for i, plan in enumerate(schedule()):
        order = plan['round_1_order'].split('|') + plan['round_2_order'].split('|')
        for n, row in enumerate(rows[i*8:(i+1)*8]):
            check(row['status'] == 'PASS' and row['resident_bytes'] == row['model_wait_s'] == 0
                  and row['scenario'] == plan['scenario'] and row['events_sha256'] == plan['events_sha256']
                  and row['variant'] == order[n] and row['sequence'] == n+1 and row['round'] == n//4 + 1
                  and row['guest_drops'] == (int(plan['snapshots']) if order[n] == 'A-drop' else 0),
                  'invalid, mixed or reordered export')
    return totals


def audit_batch(root, *, artifacts=ARTIFACTS):
    """Return 72 rows in planned order. No current VMs, build directories or image files are needed."""
    load_asb_runtime()
    from run_evaluation_matrix import matrix_fingerprint

    root = Path(root)
    campaigns = frozen(Path(artifacts))
    manifest = _manifest(root, campaigns)
    results, runs, configs = [], set(), {}
    previous_end = 0
    for plan in manifest['plan']:
        name = plan['scenario']
        folder = root / name
        campaign = campaigns[name]
        records = []
        try:
            state = _read(folder / 'matrix.json')
            context = dict(host=manifest['host'], campaign=campaign[0], inputs=identity(manifest))
            check(state['context'] == context and state['fingerprint'] == matrix_fingerprint(state['cases'], context),
                  'different experiment identity or frozen campaign')
            for directory, a in _attempts(folder, state, plan):
                case, r = a['case'], a['result']
                check(r['run_id'] and r['run_id'] not in runs, 'duplicate run ID')
                runs.add(r['run_id'])
                check(previous_end <= a['started_ns'] <= a.get('finished_ns', a['started_ns']),
                      'nonserial attempt order')
                previous_end = a.get('finished_ns', a['started_ns'])
                system = (plan['task_id'], case['backend'])
                check(configs.setdefault(system, case['config_id']) == case['config_id'],
                      'inconsistent task configuration')
                if a['status'] == 'PASS':
                    results.append(audit_run(directory, case, r, campaign, manifest))
                    records.append(dict(case | r, source_split=case['source'], cache_enabled=case['cache']))
            _check_pairs(records)
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise ValueError(f'{name} ({len(records)} accepted) — {exc}') from exc
    _totals(results)
    return results


def write_csv(rows, path):
    _totals(rows)
    with Path(path).open('w', newline='', encoding='utf-8') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path, help='batch directory with inputs.json and all nine matrices')
    parser.add_argument('--artifacts', type=Path, default=ARTIFACTS, help='root containing the original campaigns')
    parser.add_argument('--csv', type=Path, help='write the audited rows in plan order')
    args = parser.parse_args(argv)
    try:
        rows = audit_batch(args.root, artifacts=args.artifacts)
        if args.csv:
            write_csv(rows, args.csv)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        parser.error(str(exc))
    print(json.dumps(dict(status='PASS', runs=len(rows), **_totals(rows))))


if __name__ == '__main__':
    main()
