"""One replay per selected HF cell. Keep graphs, preparations and receipts separate."""
import csv
from pathlib import Path

from evaluation.rollout.backends import VARIANTS, get_profile
from evaluation.rollout.events import canonical, check, load_campaign
from evaluation.rollout.matrix import campaign_workload
from .plan import frozen, schedule

FIELDS = ['source_events_sha256', 'input', 'parent', 'variant', 'restores']


def selected(path, *, archived=False):
    """Only the read-only receipt auditor accepts historical network cases."""
    source, = (r for r in schedule() if r['scenario'] == 'hf-tvcache')
    with Path(path).open(newline='') as stream:
        reader = csv.DictReader(stream)
        check(reader.fieldnames == FIELDS, 'expected HF case columns ' + ','.join(FIELDS))
        rows = list(reader)
    seen = set()
    for n, row in enumerate(rows, 1):
        mode, parent, variant = (row[k] for k in ('input', 'parent', 'variant'))
        check(mode == 'image' or (archived and mode == 'stream'),
              f'HF replay requires offline image inputs (case {n})')
        expected = int(source['forks']) + (int(source['snapshots']) if parent == 'restore' else 0)
        key = mode, parent, variant
        check(None not in row and row['source_events_sha256'] == source['events_sha256']
              and parent in ('restore', 'resume')
              and variant in ('A', 'S', 'C') and row['restores'] == str(expected)
              and key not in seen, f'invalid, duplicate or unlocked HF case {n}')
        seen.add(key)
        row.update(sequence=n, scenario=f'{n:02}-{mode}-{parent}-{variant}')
    check(rows, 'empty HF cases')
    return rows


def campaigns_for(path, out):
    plan = selected(path)
    original, events = frozen(only_hf=True)['hf-tvcache']
    # Keep every original command, expected observation, verifier and event ID.
    meta = dict(original, hf_input=dict(input='image', protocol='frozen'),
                source_events_sha256=original['events_sha256'])
    out.mkdir(parents=True, exist_ok=True)
    local = out / 'cases.csv'
    if local.exists():
        check(selected(local) == plan, 'different batch case list')
    else:
        with local.open('x', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=FIELDS, extrasaction='ignore')
            writer.writeheader()
            writer.writerows(plan)
    folder = out / 'graphs/image'
    path = folder / 'campaign.json'
    if not path.exists():
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / 'events.jsonl').open('xb') as f:
            for event in events:
                f.write(canonical(event) + b'\n')
        with path.open('xb') as f:
            f.write(canonical(meta) + b'\n')
    graph = load_campaign(path)
    check(graph == (meta, events), 'existing HF graph differs from the frozen offline trace')
    print('image events', meta['events_sha256'], 'image', meta['image']['digest'], flush=True)
    for r in plan:
        print(r['scenario'], 'physical restores', r['restores'], flush=True)
    print(len(plan), 'replays,', sum(int(r['restores']) for r in plan), 'physical restores', flush=True)
    return plan, {r['scenario']: graph for r in plan}


def image_key(meta):
    return meta['hf_input']['input'] if 'hf_input' in meta else meta['task_id']


def required(plan):
    selected = {}
    for r in plan:
        selected.setdefault(r['input'], set()).add(VARIANTS[r['variant']])
    return selected


def preparation_target(target):
    """Keep the resolved build and conversion settings, omit rollout-only evidence.

    Preparation uses the CLI directly. Its VMs have no logical rollout IDs
    and must not enter the checkpoint/device accounting path.
    """
    prep = dict(target, persistent_shell=True, require_prepared=False)
    for key in ('host_cache_policy', 'guest_cache_policy', 'batch', 'variant'):
        prep.pop(key, None)
    return prep


async def prepare(runtime, targets, campaigns, plan):
    """No cache construction is allowed in check or run."""
    with runtime.writer_lock():
        for mode, backends in required(plan).items():
            meta = next(m for m, _ in campaigns.values() if image_key(m) == mode)
            for name in sorted(backends):
                target = preparation_target(targets[name])
                profile = get_profile(name, fair=True)
                kernel = runtime.load_kernel_profile(target['kernel_profile'])
                root = Path(target['image_cache_root'])
                job = runtime.ensure_prepared_image_caches(target, profile, kernel, [campaign_workload(meta)], root)
                record = await runtime.within_disk_reserve(job, (root,), 'HF image preparation')
                print(mode, name, 'reused' if record['reused'] else 'prepared', record['root'], flush=True)
