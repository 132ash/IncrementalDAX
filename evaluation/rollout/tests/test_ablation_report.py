"""Check formulae and publication guards without reading a measurement."""
import csv
import json
from math import isclose

import pytest

from evaluation.ablation import report
from evaluation.ablation.audit import write_csv
from evaluation.ablation.report import average, chain_row, savings, STAGES, summarize


def test_ratios_use_mean_wall_before_inversion():
    base = average([dict(elapsed_s=1., paths_per_h=14400., peak_gib=2., gib_s=4.),
                    dict(elapsed_s=3., paths_per_h=4800., peak_gib=6., gib_s=20.)])
    assert base == dict(elapsed_s=2., paths_per_h=7200., peak_gib=4., gib_s=12.)
    after = dict(elapsed_s=1.5, paths_per_h=9600., peak_gib=2., gib_s=18.)
    delta = savings(base, after)
    assert delta['elapsed_s'] == .25 and isclose(delta['paths_per_h'], 1/3)
    assert delta['peak_gib'] == .5 and delta['gib_s'] == -.5


def test_chain_sign_and_cleanup_are_consistent():
    stages = {f'chain_{s}_s': 0 for s in STAGES}
    a = dict(stages, elapsed_s=2., chain_retire_s=1., chain_release_s=1.)
    c = dict(stages, elapsed_s=1., chain_retire_s=.75, chain_release_s=.25)
    row = chain_row('case', dict(A=a, C=c))
    assert row[1] == row[-3] == '-1.00'
    assert sum(map(float, row[2:])) == float(row[1])


def test_incomplete_runs_cannot_replace_csv(tmp_path):
    path = tmp_path / 'metrics.csv'
    path.write_text('retained')
    with pytest.raises(ValueError):
        write_csv([], path)
    assert path.read_text() == 'retained'
    with pytest.raises(ValueError):
        summarize([])


def test_publishing_requires_new_protocol_and_complete_evidence(tmp_path, monkeypatch):
    for name in report.PUBLIC:
        (tmp_path / name).write_text('keep')
    manifest = tmp_path / 'inputs.json'
    manifest.write_text('{}')
    with pytest.raises(ValueError, match='historical'):
        report.export(tmp_path, tmp_path)
    manifest.write_text(json.dumps(dict(fair=True)))
    monkeypatch.setattr(report, 'audit_batch', lambda *args, **kwargs: [])
    with pytest.raises(ValueError, match='incomplete fair guest'):
        report.export(tmp_path, tmp_path)
    assert all((tmp_path / name).read_text() == 'keep' for name in report.PUBLIC)


def test_export_distinguishes_zero_inapplicable_and_unobserved(tmp_path):
    path = tmp_path / 'details.csv'
    report.write_detail(path, [dict(value=v) for v in (0, None, 'unobserved')])
    with path.open() as stream:
        assert [row['value'] for row in csv.DictReader(stream)] == ['0', '', 'unobserved']


def test_headline_uses_only_forked_cases_for_incremental_medians():
    def case(change):
        d = dict(peak_gib=change, elapsed_s=change, gib_s=change)
        return dict(comparisons={'C/S': d, 'C/A': d})
    cases = {task + '-' + policy: case(change) for task in ('hf', 'c4', 'xarray')
             for policy, change in [('grpo', .9), ('bpo', -.04), ('tvcache', .02)]}
    lead = report.headline(dict(cases=cases))
    assert '2.0%' in lead and lead.endswith('-1.0%、-1.0%、-1.0%。')
