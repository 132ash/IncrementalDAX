"""Guest-only clear controls and actual-save accounting without a VM."""
import pytest

from evaluation.workloads.runner.audit import clear_samples
from evaluation.workloads.runner.backends import CLEAR_BUILD, IDAX, SHARED_READ_BUILDS, STATIC, STREAM_BUILD
from evaluation.workloads.runner.vm.host_source import check_clear


def test_cache_clear_is_exclusive_to_the_prepared_s_guest():
    target = dict(backend=STATIC, optimization_build=CLEAR_BUILD, ram_lower="buffered", guest_expedited=True)
    flags = dict(clear_cache="Y")
    check_clear(target, flags)
    for bad in (dict(backend=IDAX), dict(optimization_build=STREAM_BUILD),
                *(dict(optimization_build=b) for b in SHARED_READ_BUILDS),
                dict(ram_lower="direct"), dict(guest_expedited=False)):
        with pytest.raises(ValueError):
            check_clear(target | bad, flags)
    for bad in (dict(clear_cache="N"), flags | dict(discard_handoff="N"), {}):
        with pytest.raises(ValueError):
            check_clear(target, bad)


def guest(history="0", mode="N"):
    return dict(native_cache=dict(clear_cache=mode, clear_counts=history))


def sample():
    first = "10 7 3 2 100 20"
    second = "2 0 2 0 20 5"
    save = dict(kind="SNAPSHOT", dax=dict(capture=dict(stages=dict(report_free_ioctl_ns=150))))
    events = [
        dict(kind="START", branch_id="a"), save | dict(branch_id="a"),
        dict(kind="FORK", branch_id="b", parent_branch_id="a"), save | dict(branch_id="b"),
        dict(kind="FORK", branch_id="x", parent_branch_id="b"),
        dict(kind="VERIFY", branch_id="x", guest_capabilities=guest(f"2\n{first}\n{second}", "Y")),
        dict(kind="FORK", branch_id="y", parent_branch_id="a"),
        dict(kind="VERIFY", branch_id="y", guest_capabilities=guest(f"1\n{first}", "Y")),
    ]
    server = dict(executable=f"/build/{CLEAR_BUILD}/integrated/cargo/release/server")
    return dict(switches=dict(clear_cache="Y"), variant="S", reclaim=False, guest_capabilities=[guest()],
                events=events, evidence=dict(services=dict(server=server)))


@pytest.mark.parametrize("build", SHARED_READ_BUILDS)
def test_shared_reader_requires_zero_clear_passes(build):
    receipt = sample()
    receipt["evidence"]["services"]["server"]["executable"] = f"/build/{build}/integrated/cargo/release/server"
    with pytest.raises(ValueError, match="unsupported build"):
        clear_samples(receipt)
    receipt["switches"] = dict(handoff_mode="3", discard_handoff="Y")
    for event in receipt["events"]:
        if event["kind"] == "VERIFY":
            event["guest_capabilities"] = guest()
    assert clear_samples(receipt) == {}
    receipt["events"][-1]["guest_capabilities"] = guest("1\n1 1 0 0 10 1")
    with pytest.raises(ValueError, match="passes"):
        clear_samples(receipt)


def test_one_row_per_real_checkpoint_including_continuation_and_zero_released():
    result = clear_samples(sample())
    assert result == {
        "a": dict(attempted=10, cleared=7, skipped=3, resident=2, scan_ns=100, confirm_ns=20),
        "b": dict(attempted=2, cleared=0, skipped=2, resident=0, scan_ns=20, confirm_ns=5),
    }
    without = sample()
    without["switches"] = {}
    for event in without["events"]:
        if event["kind"] == "VERIFY":
            event["guest_capabilities"] = guest()
    assert clear_samples(without) == {}
    without["events"][-1]["guest_capabilities"] = guest("1\n1 1 0 0 10 1")
    with pytest.raises(ValueError, match="passes"):
        clear_samples(without)


@pytest.mark.parametrize("bad,reason", [
    (guest("0", "Y"), "passes"),
    (guest("1\n10 7 3 2 100 20"), "switch"),
    (guest("1\n10 7 3 2 100 21", "Y"), "inherited"),
    (guest("1\n10 7 2 2 100 20", "Y"), "accounting"),
    (guest("1\n10 7 3 8 100 20", "Y"), "accounting"),
    (guest("1\n10 7 3 2 140 20", "Y"), "accounting"),
])
def test_refuse_changed_history_or_wrong_coverage(bad, reason):
    receipt = sample()
    receipt["events"][-1]["guest_capabilities"] = bad
    with pytest.raises(ValueError, match=reason):
        clear_samples(receipt)
