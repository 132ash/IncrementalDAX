"""Select on captured tool evidence only. No replay path is opened at this stage."""
from collections import Counter, defaultdict
import csv
import hashlib
import io
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from evaluation.rollout.backends import UPSTREAM, get_profile
from evaluation.rollout.capture_report import capture_summary
from evaluation.rollout.dag_report import audit_tree
from evaluation.rollout.diagnostics import captured_feedback
from evaluation.rollout.events import canonical, check, identity, load_campaign
from evaluation.rollout.offline_prefix import compile_campaign
from evaluation.rollout.replay.parent import check_restore_graph
from evaluation.workloads.tools.task_inputs import admit

TASKS = dict(pdf='mozilla__pdf.js-20957', cython='build-cython-ext')
SHAPES = dict(bpo='bpo', tvcache='oracle-tvcache', beam='beam-search')
TASK_ROOT = Path(__file__).resolve().parents[1] / 'workloads/tasks'
CELLS = [f'{name}-{shape}' for name in TASKS for shape in SHAPES]
ORDERS = ('ASC', 'SCA', 'CAS')
GULP = 'node_modules/gulp/index.js'
DIGEST = r'\b[a-f0-9]{64}\b'
EXTENSION = r'pyknotid/(?:spacecurves/)?(?:ccomplexity|chelpers|cinvariants)[\w.-]*\.so\b'


def read(path):
    return json.loads(path.read_bytes())


def as_csv(rows, headers=None):
    buf = io.StringIO(newline='')
    writer = csv.DictWriter(buf, fieldnames=headers or list(rows[0]), lineterminator='\n')
    writer.writeheader()
    for row in rows:
        writer.writerow({k: canonical(v).decode() if isinstance(v, (list, dict)) else v for k, v in row.items()})
    return buf.getvalue().encode()


def locked(path, content):
    if path.exists():
        check(path.read_bytes() == content, 'changed frozen input ' + str(path))
    else:
        with path.open('xb') as f:
            f.write(content)


def tool_record(event):
    p = event['payload']
    return dict(branch=event['branch_id'], turn=event['turn_id'], event=event['event_id'],
                command=p['command'], feedback_id=p['feedback_id'], exit_code=p['expected']['exit_code'])


def classify(task, command, output):
    """Conservative evidence for this experiment, restricted to the model's own tools."""
    success = output.startswith('exit_code=0\n')
    def hashes(pattern):
        # A checksum of an unrelated source file or rebuilt library on another
        # line cannot identify an unchanged extension or a linker input.
        return sorted({digest for line in output.splitlines() if re.search(pattern, line)
                       for digest in re.findall(DIGEST, line)})
    if task == 'pdf':
        start = r'(?:^|[;&|{(\n])\s*(?:[a-zA-Z_]\w*=[^\s;&|]+\s+)*'
        install = re.search(start+r'npm\s+(?:ci|i|install|rebuild|update|uninstall)\b', command)
        invalidate = re.search(r'(?:rm\s+[-\w ]*|mv\s+|>\s*)(?:\./)?node_modules\b', command)
        loaded = '/testbed/' + GULP in output
        test = re.search(start+r'(?:(?:\./|/testbed/)?node_modules/\.bin/|npx\s+(?:--no-install )?)gulp\s+\w+', command)
        fingerprints = hashes(r'node_modules/gulp/index\.js\b')
        # A failing test is still a real load. Never infer a read from the hash command alone.
        tested = re.search(r'(?:\d+ specs?|\d+ failures?|Expected |Starting .+unittest|Finished .+unittest)', output)
        used = bool((test and (tested or (success and loaded))) or
                    (loaded and re.search(r'require\(["\x27]gulp', command)))
        new = success and install and re.search(start+r'npm\s+(?:ci|i|install)\b', command)
        return bool(install or invalidate), bool(new), used, fingerprints, GULP
    if task == 'cython':
        build = re.search(r'\bbuild_ext\b|\b(?:pip|pip3)\s+install\b[^\n]*(?:pyknotid|\s\.(?:\s|$))', command)
        remove = re.search(r'(?:rm |mv |cp |>)\s*[^\n]*?(?:\.so\b|pyknotid/\s*$)', command)
        used = re.search(r'(?:from |import ).*(?:chelpers|cinvariants|ccomplexity|spacecurves|pyknotid.make)', command)
        modules = re.search(EXTENSION, output)
        return bool(build or remove), bool(success and build), bool(used and modules), hashes(EXTENSION), 'pyknotid/*.so'
    raise ValueError('unknown task')


def evidence(task, strategy, events, feedback):
    """Track versions by writer event. Inherit only along a real edge of this graph."""
    current, cuts, by_snapshot, origins = {}, [], {}, {}
    for e in events:
        b, p, kind = e['branch_id'], e['payload'], e['kind']
        if kind == 'START':
            current[b] = None
        elif kind == 'SNAPSHOT':
            version = current[b]
            cut = dict(id=p['checkpoint_id'], owner=b, turn=e['turn_id'], writer=version, readers=[],
                       invalidated=[], private_builds=[])
            cuts.append(cut)
            by_snapshot[cut['id']] = cut
            # For BPO, exclude the sequential trunk. Beam continues in new VMs only.
            origins[b] = (cut, b) if strategy == 'oracle-tvcache' else None
        elif kind == 'FORK':
            cut = by_snapshot[p['checkpoint_id']]
            current[b], origins[b] = cut['writer'], (cut, b)
        elif kind == 'TOOL':
            out = feedback[p['feedback_id']]
            check(identity(out) == p['feedback_id'], 'unbound feedback')
            changes, created, used, hashes, artifact = classify(task, p['command'], out)
            version = current[b]
            if origins.get(b):
                cut, successor = origins[b]
                inherited = cut['writer']
                matched = sorted(set(hashes) & set(inherited['sha256'])) if inherited else []
                same = bool(matched)
                if (inherited and version and version['event'] == inherited['event']
                        and used and not changes and (same or (
                            task == 'pdf' and not hashes and inherited['sha256']))):
                    previous = next((r for r in cut['readers'] if r['branch'] == successor), None)
                    if not previous or (same and not previous['digest_match']):
                        if previous:
                            cut['readers'].remove(previous)
                        cut['readers'].append(dict(tool_record(e), sha256=hashes, digest_match=same,
                                                   matched_sha256=matched))
                if changes:
                    if inherited:
                        cut['invalidated'].append(e['event_id'])
                    if created:
                        cut['private_builds'].append(tool_record(e))
                    origins[b] = None
            if changes:
                current[b] = dict(tool_record(e), sha256=hashes, artifact=artifact) if created else None
            elif version and not version['sha256'] and hashes:
                # A separate pre-fork fingerprint can identify the product
                # of a compiler that only printed its build log.
                current[b] = dict(version, sha256=hashes, fingerprint=tool_record(e))
    for cut in cuts:
        matches = Counter(h for r in cut['readers'] for h in r['matched_sha256'])
        cut['shared_sha256'] = sorted(h for h, n in matches.items() if n >= 2)
    return cuts


def contract_checks(short, shape, meta, events):
    task = TASKS[short]
    spec = admit(TASK_ROOT / task, meta['strategy'])
    m, rule = spec['manifest'], spec['verify']
    limits = meta['budgets']
    check(meta['task_id'] == task and meta['strategy'] == SHAPES[shape] and
          meta['task_version'] == identity([m, rule]) and meta['image'] == m['image']
          and meta['source'] == 'live_llm' and meta['network'] == 'offline'
          and meta['prompt_id'] == m['execution']['prompt_sha256']
          and meta['resources'] == dict(vcpu=2, memory_mib=m['resources']['memory_mib'])
          and all(meta[k] == m['execution'].get(k, {}) for k in ('cwd', 'env', 'bootstrap', 'uploads'))
          and limits['group_size'] == limits['max_live_vms'] == 4 and limits['groups'] == 1
          and len({e['group_id'] for e in events}) == 1, 'unexpected input, grade, group or quota')
    check_restore_graph(meta, events)
    counts = Counter(e['kind'] for e in events)
    if shape == 'beam':
        check((limits['width'], limits['fanout'], limits['depth']) == (1, 4, 8)
              and meta['stage_checks'] == spec['stage_checks'], 'unexpected public ranking or beam limits')
    elif shape == 'tvcache':
        audit_tree(meta['offline_prefix'], events)
    else:
        check(meta['branch_turn'] == 2, 'BPO stage not predeclared')
    check(counts['TERMINAL'] == counts['VERIFY'] > 0 and (shape == 'beam' or counts['VERIFY'] == 4)
          and all(e['payload']['terminal_reason'] == 'stop' for e in events if e['kind'] == 'TERMINAL')
          and all(all(e['payload'][k] == v for k, v in rule.items()) for e in events if e['kind'] == 'VERIFY'),
          'missing natural terminal or different verifier')


def describe(root, directory, short, shape):
    source = directory / 'frozen/campaign.json'
    raw, original = load_campaign(source)
    result = read(directory / 'measurement/result.json')
    check(result['backend_profile'] == get_profile(UPSTREAM, fair=True), 'wrong upstream sampling profile')
    capture = capture_summary(raw, original, result)
    check(capture['status'] == 'PASS' and capture['cleanup_verified'] and not capture['unverified']
          and raw['backend'] == UPSTREAM and raw['campaign_id'] == directory.name,
          'incomplete capture')
    path = source
    if shape == 'tvcache':
        path = root / 'oracle' / directory.name / 'campaign.json'
        if not path.exists():
            compile_campaign(source, None, path.parent, from_guide=True)
        with TemporaryDirectory() as tmp:
            derived = compile_campaign(source, None, tmp, from_guide=True)
            check(load_campaign(derived) == load_campaign(path), 'TVCache differs from actual prefix')
    meta, events = load_campaign(path)
    contract_checks(short, shape, meta, events)
    cuts = evidence(short, meta['strategy'], events, captured_feedback(source, original))
    qualified = [s['id'] for s in cuts if s['shared_sha256'] or
                 (short == 'pdf' and len(s['readers']) >= 2 and s['writer']['sha256'])]
    counts = Counter(e['kind'] for e in events)
    depth, checkpoint_depth = defaultdict(int), {}
    for e in events:
        if e['kind'] == 'FORK':
            depth[e['branch_id']] = checkpoint_depth[e['payload']['checkpoint_id']]
        elif e['kind'] == 'SNAPSHOT':
            # The DFS compiler can emit an entire subtree before visiting its sibling.
            level = depth[e['branch_id']] + 1
            checkpoint_depth[e['payload']['checkpoint_id']] = level
            if shape == 'tvcache':
                depth[e['branch_id']] = level
    decisions = [{**{k: e[k] for k in ('event_id', 'branch_id', 'kind', 'turn_id')},
                  **{k: v for k, v in e['payload'].items() if k != 'command'}}
                 for e in events if e['kind'] in ('PRUNE', 'SELECT', 'SCORE')]
    return dict(scenario=f'{short}-{shape}', task_id=TASKS[short], strategy=meta['strategy'],
                attempt=directory.name,
                campaign=str(path.relative_to(root)), source=str(source.relative_to(root)),
                source_events_sha256=raw['events_sha256'], events_sha256=meta['events_sha256'],
                campaign_sha256=identity(meta), journal_sha256=hashlib.sha256((directory/'journal.jsonl').read_bytes()).hexdigest(),
                image_digest=meta['image']['digest'], model=meta['provider_config']['model'],
                reasoning=meta['provider_config']['reasoning_effort'], guide=meta['guide'].get('mode', 'fixed'),
                policy_id=meta['policy_id'], qualified_cuts=qualified, cuts=cuts,
                reason='同一版本至少两路实读' if qualified else '对照，未证实两路沿用同一版本',
                depth=len(cuts)+1 if shape == 'beam' else max(depth.values(), default=0),
                peak_sample_vms=result['peak_live_vms'], starts=counts['START'], terminal_paths=counts['VERIFY'],
                snapshots=len(cuts), restores=counts['FORK']+(0 if shape == 'beam' else len(cuts)),
                tools=counts['TOOL'], pruned=counts['PRUNE'], decisions=decisions,
                early_stop=shape == 'beam' and len(cuts) < 7, sample_passed=capture['successes'])


def incomplete_reason(shape, result):
    if not result.get('service_cleanup', {}).get('verified'):
        return '清理未证实'
    if result['status'] != 'PASS':
        err = str(result.get('error'))
        if 'allocate network slot' in err:
            return '服务网络接口名冲突'
        if 'regctl' in err or 'localhost:15000' in err:
            return '隔离网络内镜像仓库不可达'
        if 'CancelledError' in err:
            return '采样中止'
        return '采样故障'
    if result['unverified'] or not result['samples']:
        return '终验不完整'
    if shape != 'beam' and result['samples'] != 4:
        return '四路不完整'
    if any(t['terminal_reason'] != 'stop' for t in result['terminals']):
        return '存在非自然终止路径'
    return None


def select(root):
    """Keep prior attempts. Earliest qualifying graph wins, otherwise keep the first control."""
    rows, attempts = [], []
    for cell in CELLS:
        short, shape = cell.split('-')
        parent = root / 'sampling' / TASKS[short]
        options = []
        for d in sorted(parent.glob(cell+'-*'), key=lambda p: int(p.name.split('-')[-1])):
            outcome = d / 'measurement/result.json'
            check(outcome.is_file(), 'wait for sampling to finish before freezing ' + d.name)
            result = read(outcome)
            info = dict(id=d.name, status=result['status'], requests=result.get('requests'),
                        cleanup_verified=result.get('service_cleanup', {}).get('verified', False),
                        receipt_sha256=hashlib.sha256(outcome.read_bytes()).hexdigest())
            reason = incomplete_reason(shape, result)
            if reason:
                attempts.append(dict(info, reason=reason))
                continue
            row = describe(root, d, short, shape)
            options.append(row)
            attempts.append(dict(info, **{key: row[key] for key in (
                'reason', 'events_sha256', 'source_events_sha256', 'policy_id', 'guide', 'model',
                'tools', 'snapshots', 'restores', 'terminal_paths', 'sample_passed', 'qualified_cuts')}))
        if options:
            rows.append(next((r for r in options if r['qualified_cuts']), options[0]))
    check(rows, 'no verified four-way captures')
    first = next((r for r in rows if r['scenario'].startswith('pdf-') and r['qualified_cuts']), None)
    if first:
        rows.insert(0, rows.pop(rows.index(first)))
    for index, row in enumerate(rows):
        row['order'] = ORDERS[index % 3]
    return dict(graphs=rows, attempts=attempts, missing=[c for c in CELLS if not any(r['scenario'] == c for r in rows)])


def _historical_inventory(root, plan, rebuilt):
    """Verify the discontinued attempt in the original b16 inventory only.

    It never enters the set of runnable scenarios. New batches have six cells.
    """
    if identity(plan) != 'dea5b9addcbafd46ae524ae8f1c568f8f235853ba422439b55341febfbc77bc5':
        return
    path = root / 'sampling/duckdb__duckdb-23413/duckdb-bpo-01/measurement/result.json'
    result = read(path)
    rebuilt['attempts'].append(dict(id=path.parents[1].name, status=result['status'],
                                    requests=result.get('requests'),
                                    cleanup_verified=result['service_cleanup']['verified'],
                                    receipt_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                                    reason=incomplete_reason('bpo', result)))
    rebuilt['missing'].extend('duckdb-' + shape for shape in SHAPES)


def freeze(root):
    if (root / 'selection.json').is_file() and (root / 'graphs.csv').is_file():
        return load_graphs(root)[0]
    plan = select(root)
    locked(root / 'selection.json', canonical(plan)+b'\n')
    locked(root / 'graphs.csv', as_csv(plan['graphs']))
    return plan


def load_graphs(root):
    plan = read(root/'selection.json')
    rows = plan['graphs']
    check(all(r['scenario'] in CELLS and r['task_id'] == TASKS[r['scenario'].split('-')[0]]
              for r in rows), 'only PDF.js and Cython are supported')
    check(all((root / 'oracle' / row['attempt'] / 'campaign.json').is_file()
              for row in rows if row['strategy'] == 'oracle-tvcache'), 'missing frozen TVCache graph')
    rebuilt = select(root)
    _historical_inventory(root, plan, rebuilt)
    check(rebuilt == plan, 'sampling inventory or selection changed after freeze')
    # Canonical JSON sorts keys. The CSV header keeps the original field order.
    check((root/'graphs.csv').read_bytes() == as_csv(rebuilt['graphs']), 'changed graph inventory')
    campaigns = {}
    for index, row in enumerate(rows):
        short, shape = row['scenario'].split('-')
        source = (root/row['source']).resolve()
        check(source.is_relative_to((root/'sampling'/TASKS[short]).resolve()), 'source outside batch')
        check(row['order'] == ORDERS[index % 3] and row['scenario'] not in campaigns,
              'changed graph or evidence')
        campaigns[row['scenario']] = load_campaign(root/row['campaign'])
    return plan, campaigns
