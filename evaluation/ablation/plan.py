"""Load the locked, offline four-path campaigns without compiling or sampling."""
from collections import Counter
import csv
from pathlib import Path

from evaluation.rollout.backends import VARIANTS
from evaluation.rollout.dag_report import STRATEGIES, TASKS, audit_tree
from evaluation.rollout.events import check, identity, load_campaign
from evaluation.workloads.tools.task_inputs import admit

PLAN = Path(__file__).with_name('plan.csv')
ARTIFACTS = PLAN.parents[1] / '.artifacts'
DEFAULT_TARGET = ARTIFACTS / 'systems-20261214/target.json'


def schedule(plan=PLAN):
    with plan.open(newline='') as stream:
        rows = list(csv.DictReader(stream))
    check([r['scenario'] for r in rows] == [f'{t}-{s}' for t in ('hf', 'c4', 'xarray') for s in STRATEGIES],
          'expected the nine locked scenarios in order')
    for r in rows:
        order = r['round_1_order'].split('|')
        check(sorted(order) == sorted(VARIANTS) and order[::-1] == r['round_2_order'].split('|'),
              'expected four variants and reverse order')
    return rows


def frozen(root=ARTIFACTS, *, only_hf=False):
    campaigns = {}
    for r in schedule():
        name = r['scenario']
        if only_hf and name not in ('hf-grpo', 'hf-tvcache'):
            continue
        task, strategy = name.split('-')
        task_id = TASKS[task]
        oracle = strategy == 'tvcache'
        directory = (root / 'hist-1214b/oracle' / task if oracle else
                     root / 'sampling' / task_id / r['campaign'] / 'frozen')
        meta, events = load_campaign(directory / 'campaign.json')
        task_spec = admit(ARTIFACTS.parent / 'workloads/tasks' / task_id, STRATEGIES[strategy])
        manifest, verify = task_spec['manifest'], task_spec['verify']
        execution = manifest['execution']
        check(meta['task_version'] == identity([manifest, verify])
              and all(meta[k] == execution.get(k, default) for k, default in
                      [('cwd', '/'), ('env', {}), ('static_inputs', []), ('bootstrap', []),
                       ('uploads', []), ('architecture', None), ('network', None)])
              and all(all(e['payload'][k] == v for k, v in verify.items())
                      for e in events if e['kind'] == 'VERIFY'), f'{name} changed inputs or verifier')
        counts = Counter(e['kind'] for e in events)
        cuts = sorted(e['branch_id'].removeprefix('g0-') + '@' + str(e['turn_id'])
                      for e in events if e['kind'] == 'SNAPSHOT' and e['payload']['purpose'] == 'rollout')
        check(meta['task_id'] == task_id == r['task_id'] and meta['campaign_id'] == r['campaign']
              and meta['source'] == 'live_llm' and meta['strategy'] == STRATEGIES[strategy]
              and meta['events_sha256'] == r['events_sha256']
              and meta['resources'] == dict(vcpu=int(r['vcpus']), memory_mib=int(r['memory_mib']))
              and meta['image'] == manifest['image'] and meta['network'] == 'offline'
              and not meta.get('uploads'), f'{name} input differs from the offline task')
        check(all(counts[k] == int(r[k.lower() + 's']) for k in ('START', 'FORK', 'SNAPSHOT', 'TOOL'))
              and counts['VERIFY'] == counts['TERMINAL'] == counts['RETIRE'] == 4
              and counts['RELEASE'] == len(cuts) == counts['SNAPSHOT']
              and '|'.join(cuts) == r['checkpoint_owners_and_turns']
              # BPO has a single recorded arrival offset. Keep it verbatim.
              and (counts['ARRIVE'] == 1 if strategy == 'bpo' else
                   [e['payload']['arrival_ns'] for e in events if e['kind'] == 'ARRIVE'] == [0] * 4),
              f'{name} schedule differs from plan')
        if oracle:
            source = campaigns[task + '-grpo'][0]
            p = meta['offline_prefix']
            check(p['source_campaign_id'] == source['campaign_id'] and p['source_campaign_sha256'] == identity(source)
                  and p['source_events_sha256'] == source['events_sha256']
                  and p['shared_tools'] == int(r['saved_tools_vs_grpo']), f'{name} wrong GRPO source')
            audit_tree(p, events)
        campaigns[name] = meta, events
    return campaigns
