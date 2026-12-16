"""Keep failed groups visible and distinguish actual file loads from setup commands."""
import pytest

from evaluation.branching.graphs import classify, incomplete_reason


def test_cython_hash_must_belong_to_extension():
    cmd = 'from pyknotid.spacecurves import chelpers'
    out = 'exit_code=1\nstdout:\n/app/pyknotid/pyknotid/spacecurves/chelpers.cpython-313.so'
    sha = '5' * 64
    assert classify('cython', cmd, out + ' ' + sha)[2:4] == (True, [sha])
    assert classify('cython', cmd, out + '\n' + sha + ' README')[3] == []


@pytest.mark.parametrize('status,reason', [
    ({'status':'FAIL','error':'allocate network slot'}, '服务网络接口名冲突'),
    ({'status':'FAIL','error':'regctl failed'}, '隔离网络内镜像仓库不可达'),
    ({'status':'FAIL','error':'CancelledError()'}, '采样中止'),
    ({'samples':1}, '四路不完整'),
    ({'unverified':1}, '终验不完整'),
    ({'terminals':[{'terminal_reason':'context_limit'}]}, '存在非自然终止路径'),
    ({}, None)
])
def test_coverage_never_filters_by_task_success(status, reason):
    result = dict(status='PASS', samples=4, terminals=[dict(terminal_reason='stop')]*4, successes=0,
                  unverified=0, service_cleanup=dict(verified=True))
    assert incomplete_reason('bpo', result | status) == reason
