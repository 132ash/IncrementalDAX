"""Use real file flags to reject missing or buffered active root bodies."""
import json
import os
from contextlib import ExitStack
from types import SimpleNamespace
import uuid

import pytest

from evaluation.ablation.setup.base import normalized_sha256
from evaluation.rollout.backends import DROP, STATIC, UPSTREAM, VARIANTS, ablation_policy, get_profile
from evaluation.rollout.matrix import campaign_cases
from evaluation.rollout.tests.test_dag_report import matrix
from evaluation.rollout.vm.root_io import check_root_io, descriptors, payloads


def test_config_owns_aliases_not_other_sandboxes(tmp_path):
    directory = tmp_path / 'overlaybd'
    directory.mkdir()
    layers = directory / 'runtime-layers'
    layers.mkdir()
    bodies = [layers / 'managed-base.commit', layers / 'snapshot.commit', directory / 'upper.data']
    for path in bodies:
        path.write_bytes(bytes(4096))
    alias = tmp_path / 'repository-hardlink'
    os.link(bodies[1], alias)
    image = dict(upper=dict(mode='hybridLogStructured', data='./upper.data'),
                 lowers=[dict(file=str(p)) for p in bodies[:2]])
    (directory / 'image.json').write_text(json.dumps(image))
    sources = payloads(SimpleNamespace(output=tmp_path), tmp_path, False)
    profile = get_profile(UPSTREAM, fair=True)
    other = tmp_path / 'upper.data'
    other.write_text('unrelated')
    with ExitStack() as stack:
        stack.enter_context(other.open('rb'))
        for path in (bodies[0], alias, bodies[2]):
            stack.callback(os.close, os.open(path, os.O_RDONLY | os.O_DIRECT))
        record = dict(storage_pid=os.getpid(), root_sources=sources, body_io_fds=descriptors(os.getpid(), sources))
        assert len(record['body_io_fds']) == 3
        assert check_root_io(record, profile)['body_direct_io']
        with pytest.raises(ValueError, match='missing'):
            check_root_io(dict(record, body_io_fds=record['body_io_fds'][1:]), profile)
        stack.enter_context(bodies[1].open('rb'))
        with pytest.raises(ValueError, match='buffered'):
            check_root_io(dict(record, body_io_fds=descriptors(os.getpid(), sources)), profile)


def test_base_hash_ignores_only_conversion_uuids(tmp_path):
    path = tmp_path / 'base.data'

    def digest(data):
        header = b'LSMT' + bytes(52) + str(uuid.uuid4()).encode() + bytes(4096-92)
        path.write_bytes(header + data + header)
        return normalized_sha256(path)

    assert digest(bytes(4096)) == digest(bytes(4096))
    assert digest(bytes(4096)) != digest(bytes(4095) + b'x')


def test_only_consistent_fair_matrix_is_permitted():
    targets = {b: dict(ablation_policy(b, fair=True), require_prepared=True, batch='fair', scenario='test',
                       a_direct_io=True, a_damon=True) for b in VARIANTS.values()}

    def plan():
        return campaign_cases(matrix()['context']['campaign'], list(targets), 2, wait='zero', targets=targets,
                              verify=True, expected_rollouts=4, checkpoint_pause_ns=100_000_000)
    assert [c['variant'] for c in plan()] == list(VARIANTS) + list(reversed(VARIANTS))
    for b, flag in [(STATIC, 'fair'), (DROP, 'a_direct_io'), (UPSTREAM, 'a_damon')]:
        targets[b][flag] = False
        with pytest.raises(ValueError):
            plan()
        targets[b][flag] = True
