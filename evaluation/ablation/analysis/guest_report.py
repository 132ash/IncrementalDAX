"""One row per observed guest. Final DAMON deltas include the shared cold prefix.

A blank delta on a cold observation is inapplicable. "unobserved" means a
counter was unavailable, distinct from observing zero bytes or zero regions.
"""
from collections import Counter
import json
from pathlib import Path

from evaluation.rollout.backends import GUEST_LIMITS
from evaluation.rollout.events import check
from evaluation.rollout.vm.damon import COUNTERS, audit_damon
from ..audit import audit_batch


def _observed(value):
    return 'unobserved' if value is None else value


def _guests(run, result):
    check(result['status'] == 'PASS' and result['fair'] is True
          and all(result[k] == run[k] for k in ('batch', 'scenario', 'variant', 'sequence',
                                                'run_id', 'events_sha256', 'build_id', 'config_id')),
          'fair guest receipt changed after audit')
    audit_damon(result)
    vms = {vm['sandbox_id']: vm for vm in result['evidence']['vms']}
    cold = {g['sandbox_id']: g for g in result['guest_capabilities']}
    roots, origins = {}, {}
    for event in result['events']:
        kind = event['kind']
        branch = (event['group_id'], event['branch_id'])
        if kind in ('START', 'FORK'):
            origins[branch] = event
        if kind == 'START':
            sample = cold[event['sandbox_id']]
            roots[event['guest_config_id']] = event['sandbox_id']
        elif kind == 'VERIFY':
            sample = event['guest_capabilities']
        else:
            continue
        origin = origins[branch]
        vm = vms[sample['sandbox_id']]
        row = {k: run[k] for k in ('batch', 'scenario', 'variant', 'round', 'sequence', 'attempt', 'run_id',
                                   'build_id', 'config_id', 'events_sha256', 'receipt')}
        row.update(phase='cold' if kind == 'START' else 'final', event_id=event['event_id'],
                   group_id=event['group_id'], branch_id=event['branch_id'], sandbox_id=sample['sandbox_id'],
                   restored=not vm['cold'], snapshot_id=origin.get('snapshot_id'),
                   parent_branch_id=origin.get('parent_branch_id'), parent_turn_id=origin.get('parent_turn_id'),
                   cold_sandbox_id=roots[event['guest_config_id']], guest_config_id=event['guest_config_id'],
                   guest_kernel_release=sample['guest_kernel_release'], guest_kernel_sha256=result['guest_kernel_sha256'],
                   memory_mib=vm['memory_mib'], free_page_reporting=vm['free_page_reporting'],
                   vmm_boot_args=vm['boot_args'], guest_cmdline=sample['cmdline'], kdamond_pid=sample['kdamond_pid'])
        for key, expected in sample['damon_expected'].items():
            row['expected.' + key] = expected
            row['actual.' + key] = sample['damon_actual'][key]
        for key in COUNTERS:
            row[key] = _observed(sample['damon_counters'][key])
            row['delta_from_cold.' + key] = (_observed(sample['damon_delta_from_cold'][key])
                                             if kind == 'VERIFY' else None)
        row.update({key: sample.get(key) for key in GUEST_LIMITS})
        row.update({'isolation.' + key: sample['isolation'][key] for key in ('inode', 'before', 'token', 'after')})
        row['status'] = 'PASS'
        yield row


def damon_rows(root, runs=None):
    """Join accepted attempts from the complete formal audit to their guest evidence."""
    root = Path(root)
    rows = []
    if runs is None:
        runs = audit_batch(root, artifacts=root.parent.parent)
    for run in runs:
        result = json.loads((root / run['receipt']).read_bytes())
        rows.extend(_guests(run, result))
    check(Counter((r['phase'], r['restored']) for r in rows) ==
          {('cold', False): 144, ('final', False): 144, ('final', True): 144},
          'incomplete fair guest observations')
    return rows
