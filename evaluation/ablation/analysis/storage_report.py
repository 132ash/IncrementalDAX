"""Export the audited state of each VM root after launch, seal or restore."""
from collections import Counter
import json
from pathlib import Path

from evaluation.rollout.backends import VARIANTS
from evaluation.rollout.events import check
from evaluation.rollout.vm.dax_evidence import validate_dax
from evaluation.rollout.vm.root_io import audit_root_io


def _join(values):
    return '|'.join(map(str, values))


def _identity(r):
    return f"{r['device']}:{r['inode']}"


def _pair(identity):
    return f'{identity[0]}:{identity[1]}'


def _dax_fields(event):
    """The snapshot owns seal and handoff costs. Each restore has its own guest ack."""
    data = event.get('dax')
    meta = data['capture'] if data else None
    seal = meta if event['kind'] == 'SNAPSHOT' else None
    guest = meta['guest_root'] if meta else None
    ack = data['guest_ack'] if data else None
    body = {r['slot']: r['kind'] for r in guest['resources'] if r['kind'] != 1} if guest else {}
    copied = None
    if data:
        # The native checkpoint measures in-place sealing. The restore path
        # accounts for clone and restore copies separately, if present.
        copied = sum(phase['data']['bytes'] for phase in data['copies'].values())
        if seal:
            copied += seal['payload_copy_bytes']
    return dict(
        tx=meta['tx'] if meta else None,
        guest_root_generation=ack['status']['root_generation'] if ack else None,
        root_ack=('PASS' if guest['ack']['ok'] and ack['restore']['ok'] and ack['thaw']['ok']
                  else 'FAIL') if ack else None,
        previous_upper=_pair(seal['previous_upper']['data']['identity']) if seal else None,
        previous_index=_pair(seal['previous_upper']['index']['identity']) if seal else None,
        active_index=_pair(data['active']['index']['identity']) if data else None,
        incremental_seal=meta['incremental_seal'] if meta else None,
        incremental_dax=guest['incremental_dax'] if guest else None,
        handoff_enabled=meta['handoff_enabled'] if meta else None,
        dax_body_slots=_join(slot for slot, k in body.items() if k == 0),
        blocked_body_slots=_join(slot for slot, k in body.items() if k == 2),
        source_slots=_join(s['slot'] for s in meta['sources']) if meta else None,
        source_live_bytes=_join(s['live_bytes'] for s in meta['sources']) if meta else None,
        installed_pages=seal['installed_pages'] if seal else None,
        private_layer_copy_bytes=copied,
        freeze_write_bytes=seal['freeze_end'] - seal['freeze_start'] if seal else None,
        index_write_bytes=seal['block_index']['build']['written_bytes'] if seal else None,
        compact_read_bytes=(seal['compaction'] or {}).get('read_bytes', 0) if seal else None,
        compact_copy_bytes=(seal['compaction'] or {}).get('copied_bytes', 0) if seal else None)


def roots(run, result):
    audit_root_io(result)
    validate_dax(result['events'], result['backend'], fair=True)
    evidence = result['evidence']
    daemon = evidence['services']['uvm-ublk-daemon']
    vms = {v['sandbox_id']: v for v in evidence['vms']}
    active = {}
    for event in result['events']:
        kind = event['kind']
        if kind not in ('START', 'SNAPSHOT', 'FORK'):
            continue
        vm = vms[event['sandbox_id']]
        current = event['post_seal_io'] if kind == 'SNAPSHOT' else vm
        sources = current['root_sources']
        upper, = [s for s in sources if s['role'] == 'upper']
        lowers = [s for s in sources if s['role'] == 'lower']
        rows = current['body_io_fds']
        meta = event.get('dax', {}).get('capture')
        sid = event['sandbox_id']
        if meta and kind == 'SNAPSHOT':
            check(active.get(sid) == _pair(meta['previous_upper']['data']['identity']),
                  'sealed body differs from the previous active DAX upper')
        active[sid] = _identity(upper)
        check(current['upper_direct_io'] is current['lower_direct_io'] is True,
              'recorded root flags differ from audited descriptors')
        row = {k: run[k] for k in ('batch', 'scenario', 'round', 'variant', 'sequence', 'run_id', 'receipt')}
        yield dict(row, kind=kind, event_id=event['event_id'], sandbox_id=event['sandbox_id'],
                   snapshot_id=event.get('snapshot_id'), generation=meta['generation'] if meta else None,
                   backing=vm['backing'], storage_pid=vm['storage_pid'], device=vm['device'], diskseq=vm['diskseq'],
                   vmm_direct=vm['vmm_direct'], vmm_cache=vm['vmm_cache'],
                   root_config=daemon.get('root_config'), upper_name=Path(upper['path']).name,
                   root_io_engine=daemon.get('root_io_engine'), upper_direct_io=current['upper_direct_io'],
                   lower_direct_io=current['lower_direct_io'], upper=_identity(upper),
                   lower_sources=_join(_identity(s) for s in lowers),
                   lower_names=_join(Path(s['path']).name for s in lowers),
                   upper_fds=sum(r['role'] == 'upper' for r in rows),
                   lower_fds=sum(r['role'] == 'lower' for r in rows),
                   direct_fds=sum(r['direct'] for r in rows),
                   fd_numbers=_join(r['fd'] for r in rows),
                   fd_sources=_join(_identity(r) for r in rows),
                   fd_roles=_join(r['role'] for r in rows),
                   fd_flags_octal=_join(oct(r['flags']) for r in rows),
                   **_dax_fields(event))


def storage_rows(root, runs):
    rows = []
    for run in runs:
        result = json.loads((root / run['receipt']).read_bytes())
        check(result['fair'] is True and result['status'] == 'PASS'
              and all(result[k] == run[k] for k in ('batch', 'scenario', 'variant', 'sequence',
                                                    'run_id', 'backend', 'build_id', 'config_id', 'events_sha256')),
              'changed storage receipt')
        rows.extend(roots(run, result))
    check(Counter((r['variant'], r['kind']) for r in rows) == {
        (variant, kind): count for variant in VARIANTS
        for kind, count in (('START', 36), ('SNAPSHOT', 24), ('FORK', 36))},
        'missing cold, seal or restore root checks')
    return rows
