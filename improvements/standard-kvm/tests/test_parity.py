"""Check opt-in build isolation, actual guest policy and file advice accounting."""
import json
from pathlib import Path
import subprocess

import pytest

from evaluation.workloads.runner.backends import FAST_BUILD, IDAX, TUNING
from evaluation.workloads.runner.vm.damon import standard_guest
from evaluation.workloads.runner.vm.host_source import policy, ram_policy, validate_advice

RUN = Path(__file__).resolve().parents[3] / "evaluation/run.sh"


@pytest.mark.parametrize("variant", ("sequential", "sparse", "ahead", "report", "combined", *TUNING))
@pytest.mark.parametrize("ram", ([], ["buffered"]))
def test_profile(tmp_path, variant, ram):
    batch = tmp_path / variant
    status = subprocess.run([RUN, "init", batch, "--standard-" + variant, *ram])
    if variant == "sequential" and ram:
        assert status.returncode and not batch.exists()
        return
    status.check_returncode()
    t = json.loads((batch / "target.json").read_bytes())
    mode = "ahead" if variant in ("ahead","combined", *TUNING) else "fastlookup"
    assert t["optimization_build"] == "standard-kvm-" + variant
    assert t["standard_prefault"] == mode and policy(t, IDAX) == "off"
    assert ram_policy(t, {"name": IDAX}) == (
        None if variant == "sequential" else "buffered" if ram else "direct")
    standard_guest(mode, dict(cmdline="native_cache.standard_prefault=3 native_cache.standard_read_opt=1",
                              native_cache=dict(standard_prefault="3", standard_read_opt="1", demand_batch="Y")))
    for diff in (dict(standard_prefault="full"), dict(host_source="on"), dict(restore_order=None),
                 dict(ram_lower="direct"), dict(ram_lower="buffered", optimization_build=FAST_BUILD)):
        with pytest.raises(ValueError):
            policy(t | diff, IDAX)


def test_ahead_limits():
    zero = dict.fromkeys(("requests", "requested", "skipped", "clipped", "submitted", "standard",
                          "bytes", "interrupted", "partial", "failed", "stalled", "aborted", "ns",
                          "file_calls", "file_bytes", "file_failed", "file_ns"), 0)
    stats = dict(restore=None, bytes=24576, standard=2, partial=0, interrupted=0, failed=0, stalled=0)
    read = dict(zero, requests=2, requested=24576, submitted=24576, bytes=24576, standard=2,
                file_calls=1, file_bytes=16384, file_ns=5)
    advice = dict(read=read, mmap=zero, hints=zero)
    validate_advice("ahead", advice, stats)
    for invalid in (dict(read=read | dict(file_failed=1)), dict(hints=read, read=zero),
                    dict(read=read | dict(file_calls=0)), dict(read=read | dict(file_bytes=12288)),
                    dict(read=read | dict(file_bytes=24576))):
        with pytest.raises(ValueError):
            validate_advice("ahead", advice | invalid, stats)


@pytest.mark.parametrize("variant", ("combined", *TUNING))
def test_publish_scope(monkeypatch, variant):
    from evaluation.workloads.runner import audit
    backend = audit.BRANCH_VARIANTS["C"]
    server = dict(executable=f"/build/standard-kvm-{variant}/integrated/cargo/release/server", env={})
    capture = dict(handoff_budget_us=0, handoff_compact=False, installed_pages=3,
                   base_installed_pages=2, incremental_installed_pages=1)
    receipt = dict(requested=dict(env=audit.get_profile(backend, fair=True)["env"]),
                   events=[dict(kind="SNAPSHOT", dax=dict(capture=capture))],
                   evidence=dict(services=dict(server=server)))
    calls = []
    monkeypatch.setattr(audit, "validate_timing", lambda event, stream: calls.append(stream))
    active = "publish" in TUNING.get(variant, ())
    enabled = {"IDAX_RAM_STREAM_HASH": "on"}
    server["env"] = enabled if active else {}
    audit.check_policy(receipt, "C")
    assert calls == [active]
    server["env"] = {} if active else enabled
    with pytest.raises(ValueError, match="RAM digest mode"):
        audit.check_policy(receipt, "C")
    server.update(executable="/other/bin/server", env=enabled)
    with pytest.raises(ValueError, match="RAM digest mode"):
        audit.check_policy(receipt, "C")
