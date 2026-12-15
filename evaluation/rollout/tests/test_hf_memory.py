"""Checks for the retained fair-1215 HF snapshot evidence."""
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
