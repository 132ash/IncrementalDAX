"""Offline HF publication checks with a sealed test graph and a retained failed attempt."""
import json

import pytest

from evaluation.ablation import hf_cases
from evaluation.ablation.analysis import hf_audit, hf_next
from evaluation.ablation.run import cases_for
from evaluation.rollout.backends import UPSTREAM, ablation_policy
from evaluation.rollout.events import identity
from evaluation.rollout.tests.test_dag_replay import oracle


def test_zero_pair_checks_build_parent_graph_and_base():
    from copy import deepcopy
    from evaluation.rollout.backends import IDAX

    plan = dict(scenario='second', input='image', parent='restore', variant='C', restores='6')
    artifacts = dict(firecracker=dict(sha256='vmm'), kernel=dict(sha256='guest'))
    baseline = dict(batch='base', plan=[plan], host='host', damon='config',
                    builds=dict(integrated=dict(build_id='old', artifacts=artifacts)),
                    campaign_ids=dict(second='sealed'), guest_args=dict(image={IDAX: 'args'}),
                    base_sha256=dict(image={IDAX: 'base'}))
    zero = deepcopy(baseline)
    zero.update(batch='changed', plan=[dict(plan, scenario='first')], campaign_ids=dict(first='sealed'))
    build = zero['builds']['integrated']
    build.update(parent_build_id='old', build_id='new')
    build['artifacts']['firecracker']['sha256'] = 'new-vmm'
    hf_audit.compare_zero(baseline, zero)
    for obj, field in ((build, 'parent_build_id'), (build['artifacts']['kernel'], 'sha256'),
                       (zero['campaign_ids'], 'first'), (zero['base_sha256']['image'], IDAX)):
        previous = obj[field]
        obj[field] = 'other'
        with pytest.raises(ValueError):
            hf_audit.compare_zero(baseline, zero)
        obj[field] = previous


def save(path, value):
    path.write_text(json.dumps(value))


@pytest.fixture
def batch(tmp_path, monkeypatch):
    hf_audit.load_asb_runtime()
    from run_evaluation_matrix import matrix_fingerprint

    root = tmp_path / 'screen'
    root.mkdir()
    graph = oracle(tmp_path)
    meta = json.loads(graph.read_bytes())
    source = meta['events_sha256']
    monkeypatch.setattr(hf_cases, 'schedule', lambda: [
        dict(scenario='hf-tvcache', events_sha256=source, forks=3, snapshots=3)])
    (root / 'cases.csv').write_text(','.join(hf_cases.FIELDS) + f'\n{source},image,restore,A,6\n')
    plan, = hf_cases.selected(root / 'cases.csv')
    name = plan['scenario']
    meta.update(task_id='hf-model-inference', network='offline', hf_input=dict(input='image', protocol='frozen'),
                source_events_sha256=source,
                resources=dict(vcpu=2, memory_mib=8192))
    save(graph, meta)
    (root / 'graphs').mkdir()
    graph.parent.rename(root / 'graphs/image')

    builds = {}
    for flavor in ('integrated', 'upstream'):
        b = builds[flavor] = dict(hf_audit.provenance(flavor, fair=True), artifacts={})
        b['build_id'] = hf_audit.build_identity(b)
    host = dict(hostname='cpu-15', kernel='6.19.9-idax-asb-host')
    target = dict(ablation_policy(UPSTREAM, fair=True), batch=root.name, build_id=builds['upstream']['build_id'],
                  require_prepared=True, hf_counters=True)
    (case,), _ = cases_for(plan, {UPSTREAM: target}, host, meta)
    manifest = dict(host=host, stage='run', fair=True, batch=root.name, plan=[plan], builds=builds,
                    damon=dict(word.split('=') for word in hf_audit.STATIC_ARGS.split()),
                    campaign_ids={name: identity(meta)}, config_ids={name: {UPSTREAM: case['config_id']}},
                    prepared=dict(image={UPSTREAM: {}}), base_sha256=dict(image={}),
                    guest_args=dict(image={UPSTREAM: hf_audit.boot_args(8192)}))
    save(root / 'inputs.json', manifest)
    context = dict(host=host, campaign=meta, inputs=identity(manifest))
    state = dict(context=context, cases=[case], status='PASS', attempts=[],
                 fingerprint=matrix_fingerprint([case], context))
    folder = root / 'runs' / name
    cleanup = dict(verified=True, processes=[], mounts=[], errors=[], ublk=[], source_fds=[], unexpected_vms=[],
                   unreleased_sandbox_handles=[], credentials_removed=True, unreleased_snapshot_count=0)
    for n, status in enumerate(('FAIL', 'PASS'), 1):
        directory = folder / f'attempt-{n:04d}'
        directory.mkdir(parents=True)
        r = dict(case, status=status, run_id=str(n), service_cleanup=cleanup)
        if n == 1:
            r['error'] = 'network'
            save(directory / 'pre-run-backing-residency.json', dict(run_id='1'))
        save(directory / 'result.json', r)
        state['attempts'].append(dict(attempt=n, status=status, started_ns=n * 10, finished_ns=n * 10 + 1,
                                      result=r, case=case, retry_reason='network' if n == 2 else ''))
    save(folder / 'matrix.json', state)

    def audited(directory, recorded, result, campaign, inputs):
        assert directory.name == 'attempt-0002' and recorded == case and result['status'] == 'PASS'
        assert campaign[0] == meta and inputs == manifest
        return dict(plan, run_id=result['run_id'], events_sha256=meta['events_sha256'], passed=3,
                    verified=4, physical_restores=6)

    monkeypatch.setattr(hf_audit, 'audit_run', audited)
    monkeypatch.setattr(hf_next, '_run', lambda root, row, campaign, weights: (row, [dict(cut=i) for i in range(3)]))
    monkeypatch.setattr(hf_audit, 'report', lambda metrics, cuts: f"{metrics[0]['passed']}/4")
    return root, folder


def test_rebuild_in_new_directory_and_read_only_audit(batch, tmp_path):
    root, _ = batch
    out = tmp_path / 'publication'
    summary = hf_audit.audit(root, export=out)
    assert summary == dict(status='PASS', batch='screen', runs=1, attempts=2, failed_attempts=1, restores=6,
                           verified=4, passed=3, cuts=3)
    assert {p.name for p in out.iterdir()} == {'cases.csv', 'metrics.csv', 'cuts.csv', 'report.md'}
    assert (out / 'report.md').read_text() == '3/4'
    for name in ('metrics.csv', 'cuts.csv'):
        assert not (root / name).exists()
        (root / name).write_bytes((out / name).read_bytes())
    assert hf_audit.audit(root) == summary
    for destination in (out, root / 'new', root):
        with pytest.raises(ValueError, match='new directory'):
            hf_audit.audit(root, export=destination)
    for name in ('metrics.csv', 'cuts.csv'):
        (root / name).write_text('tampered')
        with pytest.raises(ValueError, match=name):
            hf_audit.audit(root)
        assert (root / name).read_text() == 'tampered'
        (root / name).write_bytes((out / name).read_bytes())


@pytest.mark.parametrize('fault', ['fingerprint', 'order', 'receipt', 'cleanup', 'reused_id',
                                  'success_twice', 'retry_reason', 'omitted_failure', 'graph', 'manifest'])
def test_invalid_publication_never_writes_output(batch, tmp_path, fault):
    root, folder = batch
    state = json.loads((folder / 'matrix.json').read_bytes())
    first, last = state['attempts']
    if fault == 'fingerprint':
        state['fingerprint'] = 'wrong'
    elif fault == 'order':
        last['started_ns'] = 1
    elif fault == 'receipt':
        first['result']['error'] = 'changed'
    elif fault == 'cleanup':
        first['result']['service_cleanup']['processes'] = [123]
        save(folder / 'attempt-0001/result.json', first['result'])
    elif fault == 'reused_id':
        last['result']['run_id'] = first['result']['run_id']
        save(folder / 'attempt-0002/result.json', last['result'])
    elif fault == 'success_twice':
        first['status'] = first['result']['status'] = 'PASS'
        save(folder / 'attempt-0001/result.json', first['result'])
    elif fault == 'retry_reason':
        last['retry_reason'] = ' '
    elif fault == 'omitted_failure':
        state['attempts'] = [last]
    elif fault == 'graph':
        (root / 'graphs/image/events.jsonl').write_text('')
    elif fault == 'manifest':
        manifest = json.loads((root / 'inputs.json').read_bytes())
        manifest['builds']['integrated']['build_id'] = 'changed'
        save(root / 'inputs.json', manifest)
    save(folder / 'matrix.json', state)
    out = tmp_path / 'publication'
    with pytest.raises(ValueError):
        hf_audit.audit(root, export=out)
    assert not out.exists()


def test_reject_archived_input_before_writing_anything(tmp_path):
    from evaluation.rollout.matrix import campaign_cases
    from evaluation.rollout.replay import Replay

    source = next(p['events_sha256'] for p in hf_cases.schedule() if p['scenario'] == 'hf-tvcache')
    path = tmp_path / 'mixed.csv'
    path.write_text(','.join(hf_cases.FIELDS) + f'\n{source},image,resume,C,3\n{source},stream,restore,A,6\n')
    with pytest.raises(ValueError, match='offline image'):
        hf_cases.campaigns_for(path, tmp_path / 'out')
    assert not (tmp_path / 'out').exists()
    assert len(hf_cases.selected(path, archived=True)) == 2
    for meta in [dict(network='hf-mirror'), dict(hf_input=dict(input='stream')),
                 dict(hf_input=dict(input='image', files=[])),
                 dict(hf_input=dict(input='image', protocol='frozen'), events_sha256='new', source_events_sha256='old')]:
        with pytest.raises(ValueError, match='offline image'):
            campaign_cases(meta, [UPSTREAM], 1)
        with pytest.raises(ValueError, match='offline image'):
            Replay(None, (meta, []))


def test_frozen_image_keeps_original_event_bytes(tmp_path, monkeypatch):
    from evaluation.rollout.events import load_campaign

    path = oracle(tmp_path)
    meta, events = load_campaign(path)
    meta.update(network='offline')
    plan = dict(scenario='hf-tvcache', events_sha256=meta['events_sha256'], forks=3, snapshots=3)
    monkeypatch.setattr(hf_cases, 'schedule', lambda: [plan])
    monkeypatch.setattr(hf_cases, 'frozen', lambda **_: {'hf-tvcache': (meta, events)})
    case = tmp_path / 'image.csv'
    case.write_text(','.join(hf_cases.FIELDS) + f"\n{meta['events_sha256']},image,resume,C,3\n")
    out = tmp_path / 'out'
    rows, graphs = hf_cases.campaigns_for(case, out)
    locked, replay = graphs[rows[0]['scenario']]
    assert locked['events_sha256'] == locked['source_events_sha256'] == meta['events_sha256']
    assert events == replay and 'hf_input' not in meta
    assert (out / 'graphs/image/events.jsonl').read_bytes() == path.with_name('events.jsonl').read_bytes()
    assert hf_cases.campaigns_for(case, out) == (rows, graphs)
