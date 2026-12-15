"""The storage export must use the audited receipts even when called independently."""
import os

import pytest

from evaluation.ablation.analysis.storage_report import roots
from evaluation.rollout.backends import IDAX, STATIC, VARIANTS, get_profile
from evaluation.rollout.tests.test_dax_evidence import graph


def io_record(pid, writable, immutable):
    sources = [dict(role=role, device=dev, inode=ino, path=f'/root/{ino}')
               for role, (dev, ino) in [('upper', writable), *(('lower', i) for i in immutable)]]
    fds = [dict(source, fd=n, pid=pid, direct=True, flags=os.O_DIRECT, alias=source['path'])
           for n, source in enumerate(sources)]
    return dict(storage_pid=pid, root_sources=sources, body_io_fds=fds,
                upper_direct_io=True, lower_direct_io=True)


def example(tmp_path, variant):
    backend = VARIANTS[variant]
    run = dict(batch='fair', scenario='hf-bpo', round=1, variant=variant, sequence=1,
               run_id='run', receipt='result.json')
    events = [dict(kind='START', event_id='start', sandbox_id='parent')]
    native = backend in (STATIC, IDAX)
    daemon = dict(pid=10)
    if native:
        events.extend(graph(tmp_path, backend, 1, fair=True))
        meta = events[1]['dax']['capture']
        initial = io_record(11, meta['previous_upper']['data']['identity'], [meta['sources'][0]['identity']])
        for n, e in enumerate(events[1:], start=1):
            e['event_id'] = f'e{n}'
            data = e['dax']
            current = io_record(10 + n, data['active']['data']['identity'],
                                [s['identity'] for s in data['capture']['sources']])
            if n == 1:
                e['post_seal_io'] = current
            else:
                restored = current
    else:
        daemon.update(root_io_engine=2, upper_direct_io=True,
                      root_config='/runtime/service/overlaybd/overlaybd-global.json')
        initial = io_record(10, [2, 10], [[2, 5]])
        lowers = [[2, 5], [2, 10]]
        events.extend([dict(kind='SNAPSHOT', sandbox_id='parent', event_id='e1',
                            post_seal_io=io_record(10, [2, 11], lowers)),
                       dict(kind='FORK', sandbox_id='child-0', event_id='e2')])
        restored = io_record(10, [2, 12], lowers)
    vms = [dict(record, sandbox_id=sid, backing='idax' if native else 'overlaybd', device='ublk',
                diskseq=n, vmm_direct=True, vmm_cache='Writeback' if native else 'Unsafe')
           for n, (sid, record) in enumerate([('parent', initial), ('child-0', restored)])]
    return run, dict(backend=backend, backend_profile=get_profile(backend, fair=True), events=events,
                     runtime='/runtime', evidence=dict(vms=vms, services={'uvm-ublk-daemon': daemon}))


def test_equal_columns_and_event_costs(tmp_path):
    columns = set()
    for variant in VARIANTS:
        start, seal, restore = list(roots(*example(tmp_path / variant, variant)))
        columns.update(tuple(row) for row in (start, seal, restore))
        assert start['root_ack'] is None
        if variant in ('S', 'C'):
            assert seal['root_ack'] == restore['root_ack'] == 'PASS'
            assert seal['previous_upper'] == start['upper']
            assert restore['active_index'] != seal['active_index']
            assert seal['tx'] == restore['tx']
            assert seal['blocked_body_slots'] == ('1' if variant == 'S' else '')
            assert seal['private_layer_copy_bytes'] == restore['private_layer_copy_bytes'] == 0
            assert seal['index_write_bytes'] == 4096 and restore['index_write_bytes'] is None
            assert seal['freeze_write_bytes'] == 512 and restore['freeze_write_bytes'] is None
        else:
            assert seal['root_ack'] is None and restore['private_layer_copy_bytes'] is None
    assert len(columns) == 1


def test_refuse_invalid_ack_copy_or_wrong_initial_upper(tmp_path):
    run, result = example(tmp_path, 'S')
    seal = result['events'][1]['dax']
    seal['guest_ack']['restore']['ok'] = False
    with pytest.raises(ValueError, match='commit or thaw'):
        list(roots(run, result))
    seal['guest_ack']['restore']['ok'] = True
    seal['capture']['payload_copy_bytes'] = 1
    with pytest.raises(ValueError, match='payload copy'):
        list(roots(run, result))
    seal['capture']['payload_copy_bytes'] = 0
    result['evidence']['vms'][0].update(io_record(11, [2, 42], [[2, 5]]))
    with pytest.raises(ValueError, match='previous active DAX upper'):
        list(roots(run, result))
