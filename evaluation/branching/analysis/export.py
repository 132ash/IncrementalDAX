"""Build a shareable report without copying conversations, raw outputs or VM contents."""
import csv
from hashlib import sha256
import json

from evaluation.rollout.events import check, identity
from ..graphs import as_csv, load_graphs, read
from .report import publish


def evidence_rows(graph):
    for cut in graph['cuts']:
        def record(role, tool):
            return dict(scenario=graph['scenario'], checkpoint=cut['id'], role=role,
                        event=tool['event'], branch=tool['branch'], turn=tool['turn'],
                        exit_code=tool['exit_code'], command_sha256=sha256(tool['command'].encode()).hexdigest(),
                        feedback_id=tool['feedback_id'], artifact=cut['writer']['artifact'],
                        sha256=tool['sha256'], shared_sha256=cut['shared_sha256'],
                        qualified=cut['id'] in graph['qualified_cuts'])
        if cut['writer']:
            yield record('build', cut['writer'])
            for tool in cut['readers']:
                yield record('use', tool)


def candidates(name, events):
    """One record per real beam candidate, including early terminal leaves."""
    rows = {}
    for event in events:
        b, p = event['branch_id'], event['payload']
        kind = event['kind']
        if kind in ('START', 'FORK'):
            rows[b] = dict(scenario=name, branch=b, parent=p.get('checkpoint_id'),
                           depth=1 if kind == 'START' else p['parent_turn_id']+1,
                           public_checks={}, passed=None, action=None, termination=None, reward=None)
        elif kind == 'SCORE':
            rows[b]['public_checks'][p['check_id']] = p['score']
            rows[b]['passed'] = sum(rows[b]['public_checks'].values())
        elif kind in ('SELECT','PRUNE','TERMINAL'):
            rows[b]['action'] = kind
            rows[b]['termination'] = p.get('terminal_reason')
        elif kind == 'VERIFY':
            rows[b]['reward'] = p['task_reward']
    check(all(row['action'] for row in rows.values()), 'missing beam decision')
    return sorted(rows.values(), key=lambda row: int(row['branch'].split('-r')[-1]))


def public_files(plan, campaigns):
    graphs, evidence, search, references = [], [], [], []
    for g in plan['graphs']:
        name = g['scenario']
        meta, events = campaigns[name]
        graphs.append({k:v for k,v in g.items() if k not in ('cuts','decisions')})
        evidence.extend(evidence_rows(g))
        if g['strategy'] == 'beam-search':
            search.extend(candidates(name, events))
        if 'offline_prefix' in meta:
            references.extend(dict(scenario=name, branch=b, **ref)
                              for b,ref in meta['offline_prefix']['matches'].items())
    files = {'graphs.csv':as_csv(graphs),
             'sampling.csv': as_csv(plan['attempts'], ['id','status','requests','reason','events_sha256',
                                                        'cleanup_verified','receipt_sha256','source_events_sha256',
                                                        'policy_id','guide','model','tools','snapshots','restores',
                                                        'terminal_paths','sample_passed','qualified_cuts'])}
    for name, table in [('artifacts',evidence), ('candidates',search), ('prefixes',references)]:
        if table:
            files[name+'.csv'] = as_csv(table)
    return files


def export(root):
    plan, campaigns = load_graphs(root)
    manifest = read(root/'inputs.json')
    publish(root, manifest, plan, campaigns)
    files = public_files(plan, campaigns)
    for name in ('metrics.csv','cuts.csv','pairs.csv','results.md'):
        if (root/name).exists():
            files[name] = (root/name).read_bytes()
    with (root/'failures.csv').open(newline='') as f:
        failures = list(csv.DictReader(f))
    for failure in failures:
        failure['reason_sha256'] = sha256(failure.pop('reason').encode()).hexdigest()
    files['failures.csv'] = as_csv(failures, ['scenario','variant','attempt','phase','run_id','receipt','reason_sha256'])
    protocol = dict(batch=manifest['batch'], selection_sha256=identity(plan), inputs_sha256=identity(manifest),
                    damon=manifest['damon'], missing=plan['missing'], guest_args=manifest['guest_args'],
                    base_sha256=manifest['base_sha256'], config_ids=manifest['config_ids'],
                    builds={k:dict(build_id=v['build_id'], firecracker_sha256=v['artifacts']['firecracker']['sha256'])
                            for k,v in manifest['builds'].items()})
    files['protocol.json'] = (json.dumps(protocol, ensure_ascii=False, indent=2, sort_keys=True)+'\n').encode()
    files['SHA256SUMS'] = ''.join(f'{sha256(v).hexdigest()}  {k}\n' for k,v in sorted(files.items())).encode()
    out = root/'public'
    out.mkdir(exist_ok=True)
    for name, data in files.items():
        tmp = out/('.'+name+'.tmp')
        tmp.write_bytes(data)
        tmp.replace(out/name)
    print('verified public data', out)
