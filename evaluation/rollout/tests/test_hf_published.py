"""Check the published HF measurements without the host, model files or VM receipts."""
import csv
import json
from pathlib import Path

from evaluation.ablation.hf_cases import selected

ROOT = Path(__file__).resolve().parents[3]
PUBLIC = ROOT / 'docs/evaluation/analysis/hf-next'
TASK = ROOT / 'evaluation/workloads/tasks/hf-model-inference'
HANDOFF = ('handoff_ns', 'installed_pages', 'base_installed_pages', 'incremental_installed_pages')
TOTALS = ('physical_restores', 'create_ns', 'payload_pages', 'zero_payload_pages', 'zero_record_pages', *HANDOFF)


def read(folder, name):
    with (folder / name).open(newline='') as f:
        return list(csv.DictReader(f))


def check_batch(folder, count):
    cases = selected(folder / 'cases.csv', archived=True)
    metrics, cuts = read(folder, 'metrics.csv'), read(folder, 'cuts.csv')
    assert len(cases) == len(metrics) == len({r['run_id'] for r in metrics}) == count
    assert len(cuts) == len({r['snapshot_id'] for r in cuts}) == 3 * count
    manifest = json.loads((TASK / 'manifest.json').read_bytes())
    recipe = json.loads((TASK / 'assets.lock.json').read_bytes())['image_recipe']
    images = dict(stream=recipe['tools_image_digest'], image=manifest['image']['digest'])
    ram_pages = (manifest['resources']['memory_mib'] << 20) // 4096
    files = manifest['execution']['static_inputs']
    size = sum(f['bytes'] for f in files)
    config = sum(f['bytes'] for f in files if f['destination'].endswith('.json'))
    graphs = {}
    for case, row in zip(cases, metrics, strict=True):
        assert all(row[k] == case[k] for k in ('input', 'parent', 'variant', 'source_events_sha256'))
        assert row['image_digest'] == images[row['input']]
        assert graphs.setdefault(row['input'], row['events_sha256']) == row['events_sha256']
        assert row['events_sha256'] != row['source_events_sha256']
        assert row['status'] == 'PASS' and 0 <= int(row['passed']) <= int(row['verified']) == 4
        assert row['physical_restores'] == case['restores'] and int(row['forks']) == 3
        assert int(row['input_bytes']) == 2 * size + config
        assert 0 < float(row['sample_current_gib']) <= float(row['peak_gib'])
        assert 0 <= float(row['four_ready_s']) <= float(row['elapsed_s'])
        assert int(row['peak_live']) == 4 or float(row['four_ready_s']) == 0
        saved = {c['cut']: c for c in cuts if c['run_id'] == row['run_id']}
        assert set(saved) == {'r1@2', 'r1@6', 'r2@5'}
        first, left, right = (saved[k] for k in ('r1@2', 'r1@6', 'r2@5'))
        assert not first['weight_version'] and not first['copy_inode'] and not first['acquire_bytes']
        assert first['hf_version_groups'] == left['hf_version_groups'] + '|' + right['hf_version_groups']
        assert left['weight_version'] != right['weight_version']
        for c, branches in ((left, 'g0-r1+g0-r3'), (right, 'g0-r2+g0-r4')):
            assert c['weight_version'] and c['hf_version_groups'] == c['weight_version'] + '=' + branches
            assert c['copy_inode'] and c['copy_inode'] != c['source_inode'] and int(c['acquire_bytes']) == size
        for c in saved.values():
            assert all(c[k] == row[k] for k in ('batch', 'input', 'parent', 'variant', 'events_sha256', 'receipt'))
            assert bool(c['source_inode']) == (row['input'] == 'image')
            restore = row['parent'] == 'restore'
            assert (c['old_parent_vm'] != c['parent_vm']) == restore == bool(c['parent_exit_ns'])
            assert int(c['physical_restores']) == len(set(c['restored_vms'].split('|'))) == 1 + restore
            assert 0 <= int(c['zero_payload_pages']) <= int(c['payload_pages'])
            assert int(c['zero_record_pages']) >= 0
            assert int(c['payload_pages']) + int(c['zero_record_pages']) <= ram_pages
            if row['variant'] != 'A':
                base, delta = int(c['base_installed_pages']), int(c['incremental_installed_pages'])
                assert min(base, delta) >= 0 and int(c['installed_pages']) == base + delta
                if row['variant'] == 'S':
                    assert int(c['installed_pages']) == 0
        for key in TOTALS:
            if key in HANDOFF and row['variant'] == 'A':
                assert not row[key] and not any(c[key] for c in saved.values())
            else:
                assert int(row[key]) == sum(int(c[key]) for c in saved.values())
        assert float(row['parent_exit_s']) == sum(int(c['parent_exit_ns'] or 0) for c in saved.values()) / 1e9
    assert len(set(graphs.values())) == len(graphs)
    return metrics


def test_published_parent_policies_use_the_same_graph():
    metrics = check_batch(PUBLIC / 'baseline', 12)
    for policy, restores in [('resume', '3'), ('restore', '6')]:
        rows = [r for r in metrics if r['parent'] == policy]
        assert len(rows) == 6
        assert all(r['physical_restores'] == restores and r['passed'] == '4' for r in rows)
    assert {(r['events_sha256'], r['variant']) for r in metrics if r['parent'] == 'resume'} == {
        (r['events_sha256'], r['variant']) for r in metrics if r['parent'] == 'restore'}


def test_published_zero_uses_the_same_graph_and_a_separate_run():
    baseline = read(PUBLIC / 'baseline', 'metrics.csv')
    keys = ('input', 'parent', 'variant', 'image_digest', 'events_sha256', 'source_events_sha256', 'input_bytes')
    seen = set()
    for folder in ('zero', 'zero-pte'):
        zero, = check_batch(PUBLIC / folder, 1)
        assert zero['batch'] == 'hf-' + folder
        assert (zero['input'], zero['parent'], zero['variant']) == ('stream', 'restore', 'C')
        original, = [r for r in baseline if all(r[k] == zero[k] for k in keys)]
        assert zero['config_id'] != original['config_id']
        assert all(r['batch'] != zero['batch'] and r['run_id'] != zero['run_id'] for r in baseline)
        assert zero['run_id'] not in seen
        seen.add(zero['run_id'])
