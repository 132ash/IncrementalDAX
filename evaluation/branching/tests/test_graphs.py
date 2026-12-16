"""The performance denominator is selected before running a backend."""

import pytest

from evaluation.branching.graphs import evidence, identity, locked, as_csv, classify
from evaluation.branching.analysis.report import pairs


def test_qualifying_bpo_needs_real_children_and_unchanged_version(tmp_path):
    feedback, events = {}, []
    def emit(branch, kind, cmd=None, out=''):
        row = dict(kind=kind, branch_id=branch, event_id=str(len(events)), turn_id=len(events),
                   payload=dict(checkpoint_id='snap'))
        if cmd:
            status = 'exit_code=0\nstdout:\n'+out
            feedback[identity(status)] = status
            row['payload'].update(command=cmd, expected=dict(exit_code=0), feedback_id=identity(status))
        events.append(row)
    output = '/testbed/node_modules/gulp/index.js\n'+'a'*64+'  node_modules/gulp/index.js\n'
    command = """node -e 'require("gulp")' && ./node_modules/.bin/gulp unittestcli"""
    emit('r1', 'START')
    emit('r1', 'TOOL', 'npm ci --offline', output)
    emit('r1', 'SNAPSHOT')
    emit('r1', 'TOOL', command, output)
    for b in ['r2', 'r3', 'r4']:
        emit(b, 'FORK')
        emit(b, 'SCORE', command, output)
        emit(b, 'VERIFY', command, output)
    emit('r2', 'TOOL', 'npm ci --offline', output)
    emit('r2', 'TOOL', command, output)
    emit('r3', 'TOOL', 'sha256sum node_modules/gulp/index.js', output)
    emit('r4', 'TOOL', command, output)
    emit('r4', 'TOOL', command, output)
    cut, = evidence('pdf', 'bpo', events, feedback)
    assert [x['branch'] for x in cut['readers']] == ['r4']
    emit('r3', 'TOOL', command, output)
    cut, = evidence('pdf', 'bpo', events, feedback)
    assert cut['writer']['sha256'] == ['a'*64]
    assert set(r['branch'] for r in cut['readers']) == {'r3', 'r4'}
    assert len(cut['invalidated']) == 1
    path = tmp_path / 'graphs.csv'
    locked(path, as_csv([cut]))
    locked(path, as_csv([cut]))
    with pytest.raises(ValueError, match='changed frozen'):
        locked(path, as_csv([dict(cut, readers=[])]))
    feedback[identity('exit_code=0\nstdout:\n'+output)] = 'changed'
    with pytest.raises(ValueError, match='unbound feedback'):
        evidence('pdf', 'bpo', events, feedback)


def test_nonreading_commands_do_not_qualify():
    assert not classify('pdf', 'echo ./node_modules/.bin/gulp unittestcli', 'exit_code=0\n')[2]
    assert not classify('cython', 'ls pyknotid/cinvariants.so', 'exit_code=0\npyknotid/cinvariants.so')[2]
    with pytest.raises(ValueError, match='unknown task'):
        classify('other', 'ls', 'exit_code=0\n')


def test_one_run_per_variant_uses_signed_reductions_and_keeps_task_failures():
    base = dict(task_id='pdf', strategy='bpo', events_sha256='x', scenario='pdf-bpo', snapshots=1,
                physical_restores=4, tools=9, selection_sha256='d', shared_feedback_sha256='f',
                host_id='cpu', batch='a', image_digest='i', verified=4, passed=0, status='PASS',
                cleanup_verified=True, create_sum_s=1, executable_ready_sum_s=2, io_bytes=9, rewards='0',
                verifiers='0', peak_gib=2, gib_s=10, elapsed_s=5)
    rows = [dict(base, variant=name) for name in 'SCA']
    rows[1].update(peak_gib=1, gib_s=15, passed=2, rewards='1')
    assert not pairs(rows[:2])
    row, = pairs(rows)
    assert row['saving_vs_S_peak_gib'] == .5 and row['saving_vs_A_gib_s'] == -.5
    assert row['A_verified'] == 4 and not row['rewards_equal']
    with pytest.raises(ValueError, match='duplicate'):
        pairs(rows+[rows[0]])
    rows[0]['selection_sha256'] = 'other'
    with pytest.raises(ValueError, match='unpaired'):
        pairs(rows)


def test_two_identical_private_builds_after_an_early_cut_are_not_inherited():
    events, feedback = [], {}
    def add(branch, kind, command=None):
        payload = dict(checkpoint_id='early')
        if command:
            out = 'exit_code=0\nstdout:\n/app/pyknotid/pyknotid/cinvariants.so '+'7'*64
            feedback[identity(out)] = out
            payload.update(command=command, feedback_id=identity(out), expected={'exit_code':0})
        events.append(dict(branch_id=branch, kind=kind, payload=payload, turn_id=len(events),
                           event_id='e'+str(len(events))))
    add('r1','START')
    add('r1','SNAPSHOT')
    add('r2','FORK')
    for b in ('r1','r2'):
        add(b,'TOOL','python3 setup.py build_ext --inplace')
        add(b,'TOOL',"python -c 'from pyknotid import cinvariants; print(cinvariants.__file__)'")
    cut, = evidence('cython','oracle-tvcache',events,feedback)
    assert cut['writer'] is None and len(cut['private_builds']) == 2
    assert not cut['shared_sha256'] and not cut['readers']


def test_two_task_scope_rejects_foreign_frozen_graph_before_opening_campaign(tmp_path):
    import json
    from evaluation.branching.graphs import CELLS, TASKS, load_graphs
    assert TASKS == {'pdf': 'mozilla__pdf.js-20957', 'cython': 'build-cython-ext'}
    assert set(CELLS) == {f'{task}-{kind}' for task in ('pdf', 'cython')
                          for kind in ('bpo', 'tvcache', 'beam')}
    for name, task_id in [('other-bpo', 'other'), ('pdf-bpo', 'build-cython-ext')]:
        rows = [dict(scenario=name, task_id=task_id)]
        (tmp_path/'selection.json').write_text(json.dumps(dict(graphs=rows)))
        with pytest.raises(ValueError, match='only PDF.js and Cython'):
            load_graphs(tmp_path)
