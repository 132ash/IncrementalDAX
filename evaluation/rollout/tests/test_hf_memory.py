"""Offline checks for historical and controlled HF measurements."""
import csv
from pathlib import Path
from struct import pack_into

import pytest

from evaluation.ablation.analysis.hf_memory import FILES, PAGE, WEIGHT_SIZE, inodes, memory_index


def layer(segments):
    data = bytearray(4 * PAGE)
    data[:8] = data[-PAGE:-PAGE+8] = b'LSMT\0\1\2\0'
    pack_into('<QQQ', data, 3 * PAGE + 32, 2 * PAGE, PAGE // 16, 8 << 30)
    for i in range(PAGE // 16):
        start, size, physical = segments[i] if i < len(segments) else ((1 << 50) - 1, 0, 0)
        pack_into('<QQ', data, 2 * PAGE + 16 * i, start | size << 50, physical)
    return data


def test_dense_payload_can_have_a_split_extent_and_sparse_zero_record():
    data = layer([(0, 8, 1 << 55), (16, 3, 8), (19, 5, 11)])
    assert memory_index(data) == {2: 1}


@pytest.mark.parametrize('segments,error', [
    ([(0, 8, 8), (4, 4, 12)], 'invalid RAM segment'),
    ([(0, 7, 8)], 'not dense'),
    ([(0, 8, 16)], 'bad RAM payload offset'),
    ([(0, 8, 8), (16, 7, 1 << 55)], 'partial ZERO'),
])
def test_refuse_ambiguous_or_truncated_payload(segments, error):
    with pytest.raises(ValueError, match=error):
        memory_index(layer(segments))


def test_find_inode_across_nonconsecutive_payload_pages():
    data = bytearray(4 * PAGE)
    ino = FILES['source']
    host = 0x10000
    # The first 64 bytes end on disk page 3, the remainder starts on page 1.
    pack_into('<H', data, 4 * PAGE - 64, 0o100444)
    pack_into('<Q', data, 4 * PAGE - 16, host + 368)
    pack_into('<QI4xQ', data, PAGE, ino, 1, WEIGHT_SIZE)
    pack_into('<Q', data, PAGE + 368 - 64, host)
    pack_into('<QQ', data, PAGE + 456 - 64, 1, WEIGHT_SIZE // PAGE)
    assert inodes(data, {6: 3, 7: 1}, [ino]) == {ino: (host + 368, 1, WEIGHT_SIZE // PAGE)}
    with pytest.raises(ValueError, match='missing or ambiguous'):
        inodes(data, {7: 1}, [ino])


def test_hf_rows_match_published_cuts_and_parent_lifetimes():
    def read(name):
        path = Path(__file__).resolve().parents[3] / 'docs/evaluation' / name
        with path.open() as f:
            return list(csv.DictReader(f))

    cuts = {r['snapshot_id']: r for r in read('results/fair-cuts.csv')
            if r['scenario'] in ('hf-bpo', 'hf-tvcache') and r['variant'] in ('A', 'S', 'C')}
    rows = read('analysis/hf-memory.csv')
    assert len(cuts) == len(rows) == 24
    for r in rows:
        cut = cuts.pop(r['snapshot_id'])
        for key in ('batch', 'run_id', 'variant', 'round', 'cut', 'scenario', 'receipt', 'installed_pages'):
            assert r[key] == cut[key]
        assert int(r['children']) == len(cut['children'].split('|'))
        assert r['same_parent_after_save'] == 'True' and r['memory_devices'] == '1'
        if r['scenario'] == 'hf-bpo':
            assert int(r['parent_retire_end_ns']) <= int(r['first_restore_start_ns'])
            assert r['parent_after_restore'] == 'False'
        else:
            assert int(r['parent_retire_start_ns']) > int(r['last_restore_end_ns'])
            assert r['parent_after_restore'] == 'True'
        if r['variant'] == 'A':
            assert not r['layer_sha256'] and not r['source_regular']
        elif cut['before_task_write'] == 'False':
            for role in FILES:
                live = int(r[role + '_live_matches'])
                assert int(r[role + '_regular']) == live + 1
                assert live + int(r[role + '_shared']) == WEIGHT_SIZE // PAGE


def test_ram_body_counts_only_stored_pages_and_binds_latest_catalog_digest(tmp_path):
    from hashlib import sha256
    from evaluation.ablation.analysis.hf_memory import inspect_layer, recorded_layer

    folder = tmp_path / 'service/snapshot-store/repository/managed-layers'
    folder.mkdir(parents=True)
    data = layer([(0, 8, 1 << 55), (16, 8, 8)])
    digest = sha256(data).hexdigest()
    path = folder / f'sha256_{digest}.overlaybd.commit'
    path.write_bytes(data)
    snapshot = dict(ram_layers=[dict(digest='sha256:' + 'a'*64), dict(digest='sha256:' + digest, size=len(data))])
    assert recorded_layer(tmp_path, snapshot) == path
    info = inspect_layer(path, None, identities={})
    assert info['zero_payload_pages'] == info['payload_pages'] == 1
    assert info['zero_record_pages'] == 1
    assert info['source_shared'] is None and info['weight_pages_released_with_content'] is None
    snapshot['ram_layers'][-1]['size'] -= 1
    with pytest.raises(ValueError, match='size'):
        recorded_layer(tmp_path, snapshot)
    data[PAGE] = 1
    path.write_bytes(data)
    with pytest.raises(ValueError, match='changed RAM layer'):
        inspect_layer(path, None, identities={})


def test_stream_copy_uses_observed_inode_without_requiring_image_source(tmp_path):
    from hashlib import sha256
    from evaluation.ablation.analysis.hf_memory import inspect_layer

    data = layer([(16, 8, 8)])
    ino, mapping = 92865, 0x11223344
    pack_into('<H', data, PAGE, 0o100444)
    pack_into('<Q', data, PAGE + 48, mapping + 368)
    pack_into('<QI4xQ', data, PAGE + 64, ino, 1, WEIGHT_SIZE)
    pack_into('<Q', data, PAGE + 368, mapping)
    pack_into('<QQ', data, PAGE + 456, 1, 1)
    path = tmp_path / f'sha256_{sha256(data).hexdigest()}.overlaybd.commit'
    path.write_bytes(data)
    identities = dict(copy=dict(inode=ino, mode=0o100444))
    info = inspect_layer(path, {b'x'*PAGE: 0}, identities=identities)
    assert info['source_regular'] is None and info['copy_shared'] == 1 and info['copy_regular'] == 1
    assert info['zero_payload_pages'] == 0 and info['payload_pages'] == 1
    with pytest.raises(ValueError, match='aliased'):
        inspect_layer(path, {}, identities=dict(identities, source=identities['copy']))
    identities['copy']['inode'] = FILES['copy']
    with pytest.raises(ValueError, match='missing or ambiguous'):
        inspect_layer(path, {}, identities=identities)


def test_host_samples_are_simultaneous_at_each_actual_event_boundary():
    from evaluation.ablation.analysis.hf_next import _memory_samples

    rows = [dict(monotonic_ns=n, memory_current=n*1000, memory_stat=dict(anon=n*100, file=n*50))
            for n in (110, 120, 130, 140, 150)]
    snap = dict(start_ns=13, create_start_ns=115, create_ns=11, end_ns=138)
    samples = _memory_samples(rows, 100, snap, [dict(end_ns=31), dict(end_ns=42)])
    assert samples['before_sample_ns'] == 10
    assert samples['saved_current'] == 130000 and samples['saved_anon'] == 13000
    assert samples['restored_current'] == 150000 and samples['restored_file'] == 7500


@pytest.mark.parametrize('second,union,overlap', [
    ((1, 4), 8, 0),  # Disjoint intervals do not charge the gap.
    ((2, 5), 8, 0),  # Half-open intervals touching at one endpoint.
    ((3, 7), 7, 2),
    ((6, 9), 5, 3),
    ((5, 10), 5, 5),
])
def test_hf_acquisition_uses_host_tool_windows_only(second, union, overlap):
    from evaluation.ablation.analysis.hf_next import _acquire_windows

    transfers = {eid: dict(action=action, elapsed_ns=100) for eid, action in (
        ('e9', 'inspect'), ('e15', 'config'), ('e24', 'acquire'), ('e94', 'acquire'))}
    observed = dict(e24=dict(kind='TOOL', start_ns=5, end_ns=10),
                    e94=dict(kind='TOOL', start_ns=second[0], end_ns=second[1]))
    windows, durations = _acquire_windows(transfers, observed)
    assert windows == {'e24': (5, 10), 'e94': second}
    assert durations == dict(acquire_tool_union_s=union / 1e9, acquire_tool_overlap_s=overlap / 1e9)
    observed['e94']['end_ns'] = second[0]
    with pytest.raises(ValueError, match='invalid acquisition'):
        _acquire_windows(transfers, observed)


def test_hf_prefix_reaudit_preserves_complete_exports(tmp_path, monkeypatch):
    from evaluation.ablation.analysis import hf_next
    from evaluation.ablation.hf_cases import FIELDS

    root, output = tmp_path / 'batch', tmp_path / 'review'
    root.mkdir()
    campaigns = {mode: (dict(source_events_sha256='original'), []) for mode in ('image', 'stream')}
    rows = [dict(input=mode, parent=parent, variant=v, events_sha256=mode,
                 run_id=f'{mode}-{parent}-{v}', source_events_sha256='original', restores=restores)
            for mode in campaigns for parent, restores in [('restore', 6), ('resume', 3)] for v in 'SCA']
    with (root / 'cases.csv').open('w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)

    audited = []

    def audit(source, run, campaign, weights):
        assert source == root and campaign == campaigns[run['input']]
        audited.append(run['run_id'])
        return dict(physical_restores=run['restores']), [dict(run_id=run['run_id'], cut=i) for i in range(3)]

    monkeypatch.setattr(hf_next, 'model', lambda: None)
    monkeypatch.setattr(hf_next, '_run', audit)
    hf_next.write_results(root, rows, campaigns)
    original = {name: (root / name).read_bytes() for name in ('metrics.csv', 'cuts.csv')}
    assert [len(data.splitlines()) - 1 for data in original.values()] == [12, 36]
    audited.clear()
    metrics, cuts = hf_next.write_results(root, rows[:3], campaigns)
    assert audited == [r['run_id'] for r in rows[:3]] and (len(metrics), len(cuts)) == (3, 9)
    hf_next.write_results(root, rows[:3], campaigns, output=output)
    assert [len((output / name).read_bytes().splitlines()) - 1 for name in original] == [3, 9]
    assert all((root / name).read_bytes() == contents for name, contents in original.items())


@pytest.mark.parametrize('flavor', ['upstream', 'integrated'])
def test_ram_catalog_uses_locked_layout_and_snapshot_owner(tmp_path, flavor):
    import json
    from types import SimpleNamespace
    from uuid import uuid4
    from evaluation.rollout.vm.ram import committed_layers

    snapshot, sid = str(uuid4()), str(uuid4())
    session = SimpleNamespace(output=tmp_path, profile=dict(build_flavor=flavor), target=dict(memory_mib=8192))
    backend = SimpleNamespace(session=session)
    root = tmp_path / 'service/snapshot-store/repository'
    layers = [dict(digest='sha256:' + c*64, size=PAGE) for c in ('a', 'b')]
    source = dict(Sandbox=dict(source_sandbox_id=sid))
    if flavor == 'upstream':
        path = root / 'snapshots' / snapshot / 'snapshot.json'
        data = dict(config=dict(source=source), manifest=dict(memory_layers=layers, memory_virtual_size=8<<30))
    else:
        path = root / 'catalog/records' / (snapshot + '.json')
        data = dict(id=snapshot, source=source, committed=dict(memory_layers=layers))
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(data))
    assert committed_layers(backend, sid, snapshot) == layers
    with pytest.raises(ValueError, match='owner'):
        committed_layers(backend, str(uuid4()), snapshot)
    if flavor == 'upstream':
        session.target['memory_mib'] = 4096
        with pytest.raises(ValueError, match='size'):
            committed_layers(backend, sid, snapshot)


def test_four_ready_uses_only_final_vms_and_excludes_startup_and_teardown():
    from evaluation.ablation.analysis.hf_next import _four_ready

    events = [dict(kind='START', sandbox_id='old', end_ns=1),
              dict(kind='SNAPSHOT', parent_retire=dict(kind='RETIRE', sandbox_id='old', start_ns=2),
                   parent_restore=dict(kind='FORK', sandbox_id='parent', end_ns=8))]
    events.extend(dict(kind='FORK', sandbox_id=k, end_ns=4) for k in 'abc')
    events.extend(dict(kind='RETIRE', sandbox_id=k, start_ns=10) for k in ('parent', 'a', 'b', 'c'))
    assert _four_ready(events) == 2e-9
    events[-1]['start_ns'] = 6
    assert _four_ready(events) == 0


def test_reuse_probe_requires_discarded_data_and_refuses_zero_or_inherited_pages(monkeypatch):
    from evaluation.ablation.probes import hf_reuse

    monkeypatch.setattr(hf_reuse, 'SIZE', 2 * PAGE)
    probe = dict(byte_compare=True, bytes=2 * PAGE, pages=[dict(offset=i*PAGE, gpa=(i+2)*PAGE) for i in range(2)])
    data = dict(image_offset=2*PAGE, length=2*PAGE, discarded=True, zeroed=False)
    ram = dict(memory_size=hf_reuse.MEMORY_MIB << 20, zeroed_enabled=True, zero_pages=4,
               skipped_zero_pages=2, ranges=[data])
    assert hf_reuse.reused_pages(probe, ram) == probe['pages']
    for change in (dict(zeroed=True), dict(length=PAGE), dict(discarded=False)):
        with pytest.raises(ValueError):
            hf_reuse.reused_pages(probe, dict(ram, ranges=[dict(data, **change)]))
