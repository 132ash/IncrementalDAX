"""Offline checks for branching observations and the indexed experiment tables."""
from importlib import import_module

import pytest

from evaluation.checkpoint.pages import COUNTERS

audit = import_module("improvements.standard-kvm.scripts.indexed_audit")


def test_only_c_can_change_the_journal_or_disposal_policy():
    for backend in "SMC":
        assert audit.arm_name(backend, {}) == backend
    for combination, arm in zip(("0Y", "2N", "2Y", "3N", "3Y"), "RWTJI", strict=True):
        flags = dict(handoff_mode=combination[0], discard_handoff=combination[1])
        assert audit.arm_name("C", flags) == arm
        with pytest.raises(ValueError):
            audit.arm_name("S", flags)
    with pytest.raises(ValueError):
        audit.arm_name("C", dict(handoff_mode="3"))


def guest(n, *, missed=0, candidates=None):
    mode = "3" if n else "0"
    counts = dict(missed=missed, candidate=candidates if candidates is not None else n * 4,
                  resolved=n * 3, resident=n * 2, installed=n)
    discard = dict.fromkeys(("removed", "installed", "eligible", "sent", "acked"), n)
    cache = dict(handoff_mode=mode, count_writes="N", discard_handoff="Y" if n else "N",
                 discard_sample="0", discard_timeout="N", discard_reuse="N", demand_batch="Y",
                 standard_prefault="3", standard_read_opt="1",
                 handoff_cost="0 0 0", handoff_counts=mode + " " + " ".join(str(counts.get(k, 0)) for k in audit.JOURNAL),
                 discard_counts=" ".join(str(discard.get(k, 0)) for k in COUNTERS))
    return dict(native_cache=cache, rcu_expedited=1, rcu_normal=0, rcu_normal_after_boot=0,
                cmdline="rcupdate.rcu_expedited=1 native_cache.standard_prefault=3 native_cache.standard_read_opt=1")


def test_restore_reads_one_snapshot_twice_and_forks_two_independent_generations():
    def save(branch, count):
        return dict(kind="SNAPSHOT", branch_id=branch, dax=dict(capture=dict(installed_pages=count)))

    def fork(branch):
        return dict(kind="FORK", branch_id=branch, parent_branch_id="root")

    r = dict(switches=dict(handoff_mode="3", discard_handoff="Y"), guest_capabilities=[guest(0)], events=[
        dict(kind="START", branch_id="root"), save("root", 10),
        fork("a"), save("a", 2), dict(kind="RETIRE", branch_id="a", end_ns=12, exit_guest_capabilities=guest(12)),
        fork("b"), save("b", 5), dict(kind="RETIRE", branch_id="b", end_ns=15, exit_guest_capabilities=guest(15)),
        fork("x"), dict(kind="VERIFY", branch_id="x", end_ns=17, guest_capabilities=guest(10)),
        fork("y"), dict(kind="VERIFY", branch_id="y", end_ns=16, guest_capabilities=guest(10, missed=1))])
    counts, chains = audit.cut_counters(r)
    assert [(c["root"], c["branch"]) for c in chains] == [("root", "y"), ("a", "a"), ("b", "b")]
    assert chains[0]["missed"] == 1 and chains[0]["register_ns"] is None
    assert {b: c["discard_acked"] for b, c in counts.items()} == {"root": 10, "a": 2, "b": 5}
    assert counts["a"]["journal_resident"] == 4 and counts["b"]["journal_resolved"] == 15
    r["events"][-1]["guest_capabilities"] = guest(10, candidates=41)
    with pytest.raises(ValueError, match="sibling"):
        audit.cut_counters(r)
    del r["events"][-4:]
    counts, chains = audit.cut_counters(r)
    assert all(not c for c in counts.values()) and len(chains) == 2


def test_stage_order_depends_on_the_guest_algorithm():
    for mode, other, resident, resolved in (("2", "3", 7, 4), ("3", "2", 4, 7)):
        _, d = audit.sample(guest(1), "3", "Y")
        j = dict(candidate=9, resident=resident, resolved=resolved, installed=1)
        observed = {"cut": (j, d)}
        assert audit.delta(observed, "cut", None, mode)["journal_installed"] == 1
        with pytest.raises(ValueError, match="journal delta"):
            audit.delta(observed, "cut", None, other)


def test_proof_needs_the_entire_release_on_the_final_delivery():
    event = dict(kind="VERIFY", branch_id="r3m15", release_restored="9898 817461269 "
                 "bfa54d6eecd7a3d2a4840eddffb58eedd979627f5c6e88b8a5c8b7cb306a9d7c")
    r = dict(variant="C", events=[event])
    assert audit.is_proof("proof1", audit.release.RELEASE, r)
    with pytest.raises(ValueError, match="scope"):
        audit.is_proof("timed", audit.release.RELEASE, r)
    with pytest.raises(ValueError, match="scope"):
        audit.is_proof("proof2", audit.release.RELEASE, dict(events=[]))
    assert audit.proof(r, "I")["records"] == "9898"
    event["branch_id"] = "r2m15"
    with pytest.raises(ValueError, match="whole-release"):
        audit.proof(r, "I")


def test_no_historical_build_and_no_cost_for_failed_attempts(tmp_path):
    import json
    manifest = dict(manifest_version=2, artifacts={}, standard_kvm=dict(
        build="standard-kvm-wake", wake=True))
    for build in ("standard-kvm-wake", audit.INDEXED_BUILD):
        flags = manifest["standard_kvm"]
        flags.update(build=build, indexed=build == audit.INDEXED_BUILD)
        manifest["build_id"] = audit.build_identity(manifest)
        (tmp_path / "manifest.json").write_text(json.dumps(manifest))
        if not flags["indexed"]:
            with pytest.raises(ValueError, match="indexed"):
                audit.tables(tmp_path)
    folder = tmp_path / "pair" / "replay" / "c4-bpo" / "C"
    folder.mkdir(parents=True)
    (folder / "result.json").write_text(json.dumps(dict(status="FAIL", failure_phase="replay",
                                                       service_cleanup=dict(verified=False))))
    rows = audit.tables(tmp_path)
    assert set(rows) == {"failures"}
    assert rows["failures"][0]["cleaned"] is False
