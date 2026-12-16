"""Export one observation per accepted replay and checkpoint (96 rows).

The first_tool_* lists are in direct child order. They measure all root disk
traffic in a command window and cannot identify accesses to a particular file.
HF version groups include descendants. The HF timing windows cover the continuing
owner and immediate children only. Each window records the branch, weight-copy
event, operation, bounding event IDs and [start,end) replay timestamps in ns.
Times include entire commands, startup waits and verifier overhead. They are
proxies for possible reuse, not observed file reads, mapping or page residency.
Overlap is elapsed time with at least two branches active, counted once even
when three children overlap. The same/different version columns also count mixed
tool/verifier windows. A repeated copy is a separate version even for equal bytes.
Failed probes stay separate. In particular, the BPO e79 readiness loop polls
for HTTP 404 with curl --fail and cannot establish a successful load interval.

Depth counts tool turns from the cold root, including inherited turns. Lists use
"|" and put the continuing owner first, then its direct children in branch order.
A write in the cut turn belongs to the prefix. The suffix starts one turn later.
The task markers describe these locked commands, not all filesystem activity.
"""
import argparse
import base64
from collections import Counter, defaultdict
from itertools import pairwise
import csv
import json
from pathlib import Path
import re
import sys
from typing import NamedTuple

from evaluation.rollout.diagnostics import captured_feedback
from evaluation.rollout.events import check
from ..audit import audit_batch
from ..plan import ARTIFACTS, frozen

DEFAULT_BATCH = 'fair-1215'

GUIDE = ARTIFACTS.parent / 'workloads/profiles/v2/dag4.json'
MARKER = {'hf': 'copy_weights', 'c4': 'create_pyproject', 'xarray': 'edit_source'}


def _paths(events):
    """Expand only the ancestors of a fork, never the owner's later suffix."""
    paths, children = {}, defaultdict(dict)
    for e in events:
        branch, kind, p = e['branch_id'], e['kind'], e['payload']
        if kind == 'START':
            paths[branch] = []
        elif kind == 'FORK':
            parent, turn = p['parent_branch_id'], p['parent_turn_id']
            check(branch not in paths and len(paths[parent]) >= turn, 'missing inherited tool prefix')
            paths[branch] = paths[parent][:turn]
            children[p['checkpoint_id']][branch] = e['event_id']
        elif kind == 'TOOL':
            check(e['turn_id'] == len(paths[branch]) + 1, 'expected one tool per frozen turn')
            paths[branch].append(e)
    return paths, children


def _prefix(meta, paths, guide):
    prefix = guide[meta['task_id']]['prefix']
    check(meta['branch_turn'] == len(prefix) == 2 and prefix == meta['guide']['prefix']
          and all([e['payload']['command'] for e in path[:2]] == prefix for path in paths.values()),
          'BPO first two commands differ from dag4.json')
    return '|'.join(e['event_id'] for e in paths['g0-r1'][:2])


def _commands(tree):
    return {b: [(e['payload']['command'], e['payload']['timeout']) for e in path]
            for b, path in tree.items()}


def _failed_patches(root, campaigns, rows):
    """In three commands a missing apply_patch was followed in two cases by git diff."""
    meta, original = campaigns['xarray-grpo']
    campaign = root.parent.parent / 'sampling' / meta['task_id'] / meta['campaign_id'] / 'frozen/campaign.json'
    feedback = captured_feedback(campaign, original)
    failed = {}
    for event in campaigns['xarray-tvcache'][1]:
        p = event['payload']
        if event['kind'] == 'TOOL' and p['command'].startswith('apply_patch '):
            text = feedback.get(p['feedback_id'], '')
            check(text.count('apply_patch: command not found') == p['command'].count('apply_patch <<') > 0,
                  'unverified Xarray patch failure')
            failed[event['event_id']] = p['expected']['stderr_visible']
    check(len(failed) == 3, 'unexpected Xarray patch attempts')
    for row in rows:
        if row['scenario'] == 'xarray-tvcache':
            events = json.loads((root / row['receipt']).read_bytes())['events']
            check({e['event_id']: e['observed']['stderr_visible'] for e in events if e['event_id'] in failed}
                  == failed, 'Xarray patch stderr changed during replay')
    return set(failed)


def _write(task, e):
    p = e['payload']
    cmd = p['command']
    if p['expected']['exit_code'] != 0:
        return None
    if task == 'hf':
        if p.get('hf_action') == 'acquire':
            return MARKER[task]
        if ('model.safetensors' in cmd and '/app/model_cache/sentiment_model' in cmd
                and re.search(r'\bcp "?/opt/asb-input/', cmd)):
            return MARKER[task]
        if re.search(r'\bcat > (?:/app/)?(?:app|sentiment_api)\.py <<', cmd):
            return 'write_api'
    if task == 'c4' and re.match(r'cat > (?:/app/)?pyproject\.toml <<', cmd):
        return MARKER[task]
    if (task == 'xarray' and 'xarray/core/' in cmd and '.write_text(' in cmd
            and p['expected']['stderr_bytes'] == 0):
        return MARKER[task]
    return None


def _join(items):
    return '|'.join(map(str, items))


def _cut(task, e, paths, children, failed):
    owner, turn = e['branch_id'], e['turn_id']
    direct = children[e['payload']['checkpoint_id']]
    branches = [owner, *sorted(direct)]
    check(direct and all(paths[b][:turn] == paths[owner][:turn] for b in branches),
          'wrong checkpoint inheritance')
    core, suffix = [], []
    for branch in branches:
        writes = [(x, _write(task, x)) for x in paths[branch]]
        first = next((x for x, k in writes if k == MARKER[task]), None)
        later = next(((x, k) for x, k in writes[turn:] if k), None)
        check(first and later, f'missing task write on {branch}')
        core.append(first)
        suffix.append(later)
    return dict(parent=owner, cut_turn=turn, parent_tool_turns=len(paths[owner]),
                depth_fraction=turn / len(paths[owner]), snapshot_event=e['event_id'],
                children=_join(branches[1:]), fork_events=_join(direct[b] for b in branches[1:]),
                child_tool_turns=_join(len(paths[b]) for b in branches[1:]),
                task_write_marker=MARKER[task], before_task_write=turn < core[0]['turn_id'],
                first_task_write_turns=_join(x['turn_id'] for x in core),
                first_task_write_events=_join(x['event_id'] for x in core),
                first_suffix_write_turns=_join(x['turn_id'] for x, _ in suffix),
                first_suffix_write_offsets=_join(x['turn_id'] - turn for x, _ in suffix),
                first_suffix_write_events=_join(x['event_id'] for x, _ in suffix),
                first_suffix_write_kinds=_join(k for _, k in suffix),
                failed_patch_events=_join(x['event_id'] for b in branches for x in paths[b][turn:]
                                          if x['event_id'] in failed))


def _storage(events, native):
    """Increment relative to this VM's last root, including a root inherited on FORK."""
    previous, snapshots = {}, {}
    for event in events:
        if event['kind'] not in ('SNAPSHOT', 'FORK'):
            continue
        check(('dax' in event) is native, 'unexpected or missing checkpoint evidence')
        data = dict(new_sources=None, new_source_live_bytes=None, new_source_identities=None,
                    installed_pages=None, handoff_ns=None, compact_copy_bytes=None)
        if native:
            capture = event['dax']['capture']
            sources = {tuple(s['identity']): s['live_bytes'] for s in capture['sources']}
            base = tuple(capture['guest_root']['base_identity'])
            sid = event['sandbox_id']
            fresh = sorted(sources.keys() - previous.get(sid, {base}))
            previous[sid] = set(sources)
            data.update(new_sources=len(fresh), new_source_live_bytes=sum(sources[k] for k in fresh),
                        new_source_identities=_join(f'{dev}:{inode}' for dev, inode in fresh),
                        installed_pages=capture['installed_pages'], handoff_ns=capture['handoff_ns'],
                        compact_copy_bytes=(capture['compaction'] or {}).get('copied_bytes', 0))
        if event['kind'] == 'SNAPSHOT':
            snapshots[event['event_id']] = data
    return snapshots


def _first_tools(cut, paths, observed):
    events, durations, reads, writes = [], [], [], []
    for branch, fork_id in zip(cut['children'].split('|'), cut['fork_events'].split('|'), strict=True):
        event_id = paths[branch][cut['cut_turn']]['event_id']
        tool, fork = observed[event_id], observed[fork_id]
        before, after = tool['root_io_before'], tool['root_io_after']
        check(tool['branch_id'] == fork['branch_id'] == branch and tool['kind'] == 'TOOL'
              and fork['kind'] == 'FORK' and tool['start_ns'] >= fork['end_ns']
              and before['diskseq'] == after['diskseq'], 'wrong first tool or root disk')
        events.append(event_id)
        durations.append(tool['elapsed_ns'])
        reads.append(512 * (after['read_sectors'] - before['read_sectors']))
        writes.append(512 * (after['write_sectors'] - before['write_sectors']))
    check(min(reads + writes) >= 0, 'reversed root I/O counters')
    return dict(first_tool_events=_join(events), first_tool_ns=_join(durations),
                first_tool_root_read_bytes=_join(reads), first_tool_root_write_bytes=_join(writes))


def _drop_fields(snapshot, variant):
    """Keep individual interventions alongside their direct children's first I/O."""
    drop = snapshot.get('guest_drop')
    check((drop is not None) == (variant == 'A-drop'), 'unexpected checkpoint intervention')
    fields = ('rpc_ns', 'sync_ns', 'drop_ns', 'gap_ns', 'cached_reduction_kib', 'cached_residual_kib')
    values = {key: drop[key] if drop else None for key in fields}
    for stage in ('before_sync', 'after_sync', 'after_drop'):
        for key in ('Cached', 'Dirty', 'Writeback', 'Shmem', 'Mapped'):
            values[f'{stage}.{key}_kib'] = drop[stage]['meminfo_kib'][key] if drop else None
    return values


MODEL_DIR = '/app/model_cache/sentiment_model'
MODEL_LOAD = 'AutoModelForSequenceClassification.from_pretrained('
LAUNCH = re.compile(r'\bnohup [^\n]*?\bpython3? -u (?:/app/)?(app|sentiment_api)\.py\b')


def _hf_proxies(events):
    """Recognize the locked model loads. Writing service source alone loads nothing."""
    scripts, launching = {}, {}
    proxies = []
    for event in events:
        branch, eid = event['branch_id'], event['event_id']
        if event['kind'] == 'VERIFY':
            cmd = event['payload']['command']
            encoded, = re.findall(r'printf %s (\S+) \| base64 -d > /tests/test_outputs\.py', cmd)
            body = base64.b64decode(encoded, validate=True).decode()
            check('tests["test_model_downloaded"]()' in cmd and f'model_path = "{MODEL_DIR}"' in body
                  and MODEL_LOAD + 'model_path)' in body, 'unrecognized HF verification command')
            proxies.append((branch, 'verify', eid, eid))
        if event['kind'] != 'TOOL':
            continue
        cmd = event['payload']['command']
        if MODEL_LOAD in cmd:
            check(MODEL_DIR in cmd or "/ 'model_cache' / 'sentiment_model'" in cmd,
                  'unexpected model directory')
            script = re.search(r'\bcat > (?:/app/)?(app|sentiment_api)\.py <<', cmd)
            if script:
                scripts[branch] = script.group(1)
            else:
                compare = 'model.safetensors' in cmd and 'cmp "/opt/asb-input/$file"' in cmd
                proxies.append((branch, 'compare_load' if compare else 'load', eid, eid))
        launch = LAUNCH.search(cmd)
        if launch:
            check(scripts.get(branch) == launch.group(1) and branch not in launching,
                  'unmatched HF service start')
            launching[branch] = eid
            cmd = cmd[launch.start():]
        if branch in launching and '5000' in cmd and ('curl ' in cmd or 'socket.create_connection(' in cmd):
            # Background launch may return well before the model is loaded.
            proxies.append((branch, 'service', launching.pop(branch), eid))
    check(not launching, 'HF service has no matching readiness check')
    return proxies


class _Window(NamedTuple):
    branch: str
    version: str
    operation: str
    events: str
    start_ns: int
    end_ns: int


def _overlap(windows):
    """Integrate disjoint intervals, counting distinct branches, not pairs of events."""
    boundaries = sorted({t for w in windows for t in (w.start_ns, w.end_ns)})
    same = different = tool = verify = peak = 0
    for start, end in pairwise(boundaries):
        active = [w for w in windows if w.start_ns <= start < w.end_ns]
        branches = {w.branch for w in active}
        peak = max(peak, len(branches))
        versions = {w.version for w in active}
        delta = end - start
        if len(branches) > len(versions):
            same += delta
        if len(versions) > 1:
            different += delta
        if len({w.branch for w in active if w.operation != 'verify'}) > 1:
            tool += delta
        if len({w.branch for w in active if w.operation == 'verify'}) > 1:
            verify += delta
    return dict(hf_same_version_overlap_ns=same, hf_different_version_overlap_ns=different,
                hf_tool_overlap_ns=tool, hf_verify_overlap_ns=verify, hf_peak_proxy_branches=peak)


def _hf_access(cut, paths, proxies, observed):
    if cut['task_write_marker'] != MARKER['hf']:
        return dict(hf_version_groups=None, hf_inherited_readers=None, hf_proxy_windows=None,
                    hf_failed_tool_events=None, hf_failed_verifiers=None, **dict.fromkeys(_overlap([])))
    turn, owner = cut['cut_turn'], cut['parent']
    direct = [owner, *cut['children'].split('|')]
    versions, groups = {}, defaultdict(list)
    for branch, path in sorted(paths.items()):
        if path[:turn] != paths[owner][:turn]:
            continue
        writer, = [e for e in path if _write('hf', e) == MARKER['hf']]
        version = versions[branch] = writer['event_id']
        groups[version].append(branch)
        check(observed[version]['observed']['exit_code'] == 0, 'HF weight copy command failed')
    windows, failures, failed_tools = [], [], []
    for branch, operation, start_id, end_id in proxies:
        if branch not in direct:
            continue
        start, end = observed[start_id], observed[end_id]
        if operation == 'verify':
            if end['task_reward'] != 1:
                failures.append(end_id)
                continue
        elif start['turn_id'] <= turn:
            continue
        elif start['observed']['exit_code'] or end['observed']['exit_code']:
            failed_tools.extend(e for e in dict.fromkeys((start_id, end_id))
                                if observed[e]['observed']['exit_code'])
            continue
        version = versions[branch]
        check(observed[version]['end_ns'] <= start['start_ns'] < end['end_ns'],
              'HF model use precedes its copy')
        ids = start_id if start_id == end_id else f'{start_id}-{end_id}'
        windows.append(_Window(branch, version, operation, ids, start['start_ns'], end['end_ns']))
    inherited = [] if cut['before_task_write'] else [
        b for b in direct if any(w.branch == b and w.version == versions[owner] for w in windows)]
    return dict(hf_version_groups=_join(f"{v}={'+'.join(branches)}" for v, branches in groups.items()),
                hf_inherited_readers=_join(inherited),
                hf_proxy_windows=_join(':'.join(map(str, w)) for w in windows),
                hf_failed_tool_events=_join(failed_tools), hf_failed_verifiers=_join(failures),
                **_overlap(windows))


def export(root, rows=None):
    """Use the accepted observations in plan order. Supplied rows must come from audit_batch."""
    root = Path(root)
    if rows is None:
        rows = audit_batch(root, artifacts=root.parent.parent)
    campaigns = frozen(root.parent.parent)
    guide = json.loads(GUIDE.read_bytes())
    failed = _failed_patches(root, campaigns, rows)
    output, expected = [], Counter()
    for name, (meta, events) in campaigns.items():
        task, mode = name.split('-')
        if mode == 'grpo':
            continue
        paths, children = _paths(events)
        prefix = ''
        if mode == 'bpo':
            prefix = _prefix(meta, paths, guide)
        else:
            original, _ = _paths(campaigns[task + '-grpo'][1])
            check(_commands(paths) == _commands(original), 'expanded paths differ from GRPO')
        proxies = _hf_proxies(events) if task == 'hf' else []
        cuts = [_cut(task, e, paths, children, failed if name == 'xarray-tvcache' else set())
                for e in events if e['kind'] == 'SNAPSHOT']
        for cut in cuts:
            expected.update((name, cut['snapshot_event'], variant, n)
                            for variant in ('A', 'A-drop', 'S', 'C') for n in (1, 2))
        for run in rows:
            if run['scenario'] != name:
                continue
            receipt = json.loads((root / run['receipt']).read_bytes())
            check(receipt['fair'] is True and receipt['status'] == 'PASS'
                  and run['batch'] == root.name and run['events_sha256'] == meta['events_sha256']
                  and all(receipt[k] == run[k] for k in ('batch', 'run_id', 'scenario', 'variant',
                                                          'sequence', 'config_id', 'events_sha256')),
                  'wrong fair receipt')
            observed = {e['event_id']: e for e in receipt['events']}
            native = run['variant'] in ('S', 'C')
            storage = _storage(receipt['events'], native)
            check(len(storage) == len(cuts) and (not native or all(
                sum(s[k] for s in storage.values()) == run[k]
                for k in ('new_sources', 'new_source_live_bytes', 'installed_pages'))),
                'inconsistent checkpoint totals')
            for cut in cuts:
                snapshot = observed[cut['snapshot_event']]
                key = cut['parent'].removeprefix('g0-') + '@' + str(cut['cut_turn'])
                fields = {k: run[k] for k in ('batch', 'scenario', 'variant', 'round', 'sequence',
                                               'run_id', 'config_id', 'events_sha256', 'receipt')}
                output.append(dict(**fields, cut=key, **cut, snapshot_id=snapshot['snapshot_id'],
                                   create_ns=snapshot['create_ns'], dag4_prefix_match=True if prefix else 'n/a',
                                   dag4_prefix_events=prefix, **storage[cut['snapshot_event']],
                                   **_drop_fields(snapshot, run['variant']),
                                   **_first_tools(cut, paths, observed), **_hf_access(cut, paths, proxies, observed)))
    check(len(output) == 96 and Counter((r['scenario'], r['snapshot_event'], r['variant'], r['round'])
                                        for r in output) == expected, 'incomplete checkpoint matrix')
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', nargs='?', type=Path, default=ARTIFACTS / 'ablation' / DEFAULT_BATCH)
    rows = export(parser.parse_args().root.resolve())
    writer = csv.DictWriter(sys.stdout, fieldnames=list(rows[0]), lineterminator='\n')
    writer.writeheader()
    writer.writerows(rows)


if __name__ == '__main__':
    main()
