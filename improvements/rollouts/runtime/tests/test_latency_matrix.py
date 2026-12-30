"""Check matched VMM identity and kernel policy readback."""

import pytest

from evaluation.workloads.runner.backends import READAROUND_BUILD, STREAM_BUILD
from evaluation.workloads.runner.vm.host_source import check_base_policy
from evaluation.setup.experiment.prepare import compare_vmm


def test_only_vmm_can_change_and_policy_is_observed():
    old = dict(standard_kvm=dict(build=STREAM_BUILD, stream=True), optimization_inputs={}, parent_build_id="p",
               artifacts=dict(firecracker=dict(sha256="a"), kernel=dict(sha256="k")))
    new = dict(old, standard_kvm=dict(old["standard_kvm"], build=READAROUND_BUILD, readaround=True),
               artifacts=dict(old["artifacts"], firecracker=dict(sha256="b")))
    compare_vmm(old, new)
    new["artifacts"]["kernel"] = dict(sha256="unexpected")
    with pytest.raises(ValueError, match="VMM"):
        compare_vmm(old, new)
    sequential = dict(base_normal=0, base_sequential=1, base_failed=0)
    check_base_policy(READAROUND_BUILD, sequential)
    for build, counters in ((STREAM_BUILD, sequential), (READAROUND_BUILD, dict(sequential, base_failed=1)),
                            (READAROUND_BUILD, dict(base_normal=1, base_failed=0))):
        with pytest.raises(ValueError, match="readahead"):
            check_base_policy(build, counters)
