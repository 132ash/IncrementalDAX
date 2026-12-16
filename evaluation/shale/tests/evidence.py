"""Publish correctness-only facts from KVM, artifact and optional frozen input tests."""
import argparse
import json
from pathlib import Path
import re

from evaluation.branching.graphs import as_csv, read
from evaluation.rollout.events import check, load_campaign
from evaluation.shale.src.build import HERE, digest
from evaluation.shale.src.worker import MODES, audit

ROOT = HERE.parent


def files(folder, mode):
    r = read(folder / 'receipt.json')
    vms = r['vms']
    parent, *children = list(vms.values())
    check(r['passed'] and r['kind'] == 'correctness-only' and len(vms) == 5
          and all(c['parent'] == 'vm-000001' and c['parent_ram_inode'] == parent['ram_inode']
                  and c['guest']['shell_pid'] == parent['guest']['shell_pid']
                  and c['start_ns'] > parent['exit_ns']
                  and c['storage']['upper.raw-' + str(parent['upper_inode'])] ==
                      ('O_DIRECT' if mode == 'shale-blk' else 'r--s') for c in children)
          and max(c['executable_ns'] for c in children[1:]) < min(c['exit_ns'] for c in children[1:])
          and min(c['start_ns'] for c in children[1:]) > children[0]['exit_ns'], 'wrong physical restores')
    expected = [f['sha256'] for f in r['files']]
    check(expected and all(re.findall(r'\b[a-f0-9]{64}\b', replies[-1]['stdout']) == expected
                           and replies[-1]['exit_code'] == 0 for sid, replies in r['replies'].items()
                           if sid != 'vm-000001'), 'artifact mismatch')
    for f in r['files']:
        yield dict(mode=mode, task=r['image']['task'], image=r['image']['image']['digest'],
                   source=r['image']['index_and_body_sha256'], **f, matched_restores=len(children),
                   sealed_inode=parent['upper_inode'], ram_inode=parent['ram_inode'],
                   receipt_sha256=digest(folder / 'receipt.json'))


def publish(args):
    kvm, artifacts, graphs = [], [], []
    build = None
    for mode in MODES:
        storage = read(args.kvm / mode / 'receipt.json')
        build = build or storage['build']
        check(storage['build'] == build and storage['mode'] == mode and len(storage['runs']) == 6,
              'inconsistent KVM receipt')
        for r in storage['runs']:
            kvm.append(dict(mode=mode, base_sha256=storage['parent_sha256'],
                            **{k:r.get(k) for k in ('name', 'inherited', 'written', 'upper_inode',
                                                   'parent_ram_inode', 'copy_up_count', 'storage')}))
        for task in ('pdf', 'cython'):
            artifacts.extend(files(args.extents / mode / task, mode))
        for campaign_path, output in args.graph:
            campaign = load_campaign(campaign_path)
            meta, events = campaign
            path = output / mode / 'result.json'
            r = read(path)
            check(r['kind'] == 'correctness-only' and r['prototype'] == mode, 'wrong receipt')
            summary = audit(campaign, r)
            graphs.append(dict(mode=mode, campaign=meta['campaign_id'], events_sha256=meta['events_sha256'],
                               status=r['status'], events=len(events), tools=r['returned_tools'],
                               saves=len(r['snapshot_lifetimes']), restores=r['physical_restores'],
                               verified=r['verified_rollouts'], passed=r['successful_rollouts'],
                               rewards=summary['rewards'], selection_sha256=summary['selection_sha256'],
                               feedback_changes=len(r['different_tool_ids']),
                               shared_feedback_changes=summary['shared_feedback_diffs'], receipt_sha256=digest(path)))
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / 'build.json').write_text(json.dumps(build, indent=2) + '\n')
    for name, rows in [('kvm',kvm), ('artifacts',artifacts), ('graphs',graphs)]:
        if rows:
            (args.out / (name + '.csv')).write_bytes(as_csv(rows))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kvm', type=Path, required=True)
    parser.add_argument('--extents', type=Path, required=True)
    parser.add_argument('--graph', type=Path, nargs=2, action='append', default=[], metavar=('CAMPAIGN', 'OUTPUT'))
    parser.add_argument('--out', type=Path, required=True)
    publish(parser.parse_args())
