"""Check timing, counter deltas, sampling and pairing on synthetic receipts."""
from hashlib import sha256
import json

import pytest

from evaluation.checkpoint import report, run
from evaluation.checkpoint.pages import COUNTERS, RECORD, _decode


def counts(n, **kwargs):
    stats = dict.fromkeys(COUNTERS, 0)
    for k in ("removed", "installed", "eligible", "sent", "acked", "samples", "peak_held"):
        stats[k] = n
    return dict(stats, **kwargs)


def test_cut_difference_preserves_current_sample_count_and_high_water():
    first = counts(100, calls=1, wait_ns=1000)
    second = counts(104, calls=2, wait_ns=1500, samples=4, peak_held=100,
                    acked=103, failed=1, timeouts=1)
    delta = report.counter_delta(second, first)
    assert delta == counts(4, calls=1, wait_ns=500, peak_held=100, acked=3, failed=1, timeouts=1)
    for change in (dict(held=1), dict(lost=1), dict(bad_sentinel=1), dict(sentinels=1),
                   dict(wait_ns=990), dict(acked=104), dict(timeouts=2), dict(peak_held=1026)):
        with pytest.raises(ValueError):
            report.counter_delta(dict(second, **change), first)


def test_guest_chain_end_does_not_sum_sibling_prefixes():
    flags = run.controls("django", "T", False)
    cache = dict(flags, count_writes="N", handoff_counts="2" + " 0" * len(report.JOURNAL),
                 discard_counts=" ".join(map(str, counts(7, samples=0).values())))
    events = [dict(kind="RETIRE", branch_id=b, exit_guest_capabilities=dict(native_cache=cache))
              for b in ("g1r2", "g2r0", "g2r1")]
    rows = list(report.guest_counters(events, flags, "django", "T"))
    assert [(r["branch"], r["discard_acked"]) for r in rows if r["chain_end"]] == [("g1r2", 7)]
    cache["discard_sample"] = "128"
    with pytest.raises(ValueError, match="switch"):
        list(report.guest_counters(events, flags, "django", "T"))


def test_sampled_totals_are_not_extrapolated_or_deanonymized(tmp_path):
    raw = b"".join(RECORD.pack(1, 42, 9, i * 4096, (i + 1) * 4096, 5, 1, 0, 8, 31,
                               0, i, sha256(bytes([i]) * 4096).digest()) for i in (0, 128))
    (tmp_path / "trunk1.bin").write_bytes(raw)
    pages, _ = _decode(raw, 128)
    for p, target in zip(pages, (None, 4096), strict=True):
        p.update(source_match=True, sector_match=None, ram_discarded=True,
                 ram_parent="hole", ram_parent_content="unknown", ram_record="payload",
                 ram_content="target" if target else "zeros", ram_export_bytes=4096,
                 ram_target_bytes=target, sampled_location_count=1, sentinel_ok=None)
    item = dict(digest=sha256(raw).hexdigest(), stats=counts(129, samples=2), pages=pages)
    result = dict(next_samples=dict(trunk1=item), switches=run.controls("ruff", "T", True),
                  versions={}, treatment="T")
    save = dict(branch_id="trunk1", dax=dict(capture=dict(installed_pages=129)))
    row, public = report.samples(tmp_path, result, save, {})
    assert row["installed"] == 129 and row["sampled_installed"] == 2
    assert row["target_bytes"] == 4096 and row["same"] == row["ambiguous"] == 1
    assert public[0]["ram_target_bytes"] is None
    assert all({"gpa", "ino", "sector", "original_sha256"}.isdisjoint(p) for p in public)
    pages[0]["ram_discarded"] = False
    with pytest.raises(ValueError):
        report.samples(tmp_path, result, save, {})
    pages[0]["ram_discarded"] = True
    (tmp_path / "trunk1.bin").write_bytes(raw[::-1])
    with pytest.raises(ValueError, match="digest"):
        report.samples(tmp_path, result, save, {})


def test_missing_measurements_and_pairing_constraints():
    assert report.sum_if([], "ns") is None
    assert report.sum_if([dict(ns=5), {}], "ns") is None
    assert report.sum_if([dict(ns=5), dict(ns=None)], "ns") is None
    assert report.sum_if([dict(ns=0), dict(ns=0)], "ns") == 0
    baseline = dict(app="ruff", arm="M", graph="g", image="i", feedback_sha256="f",
                    confirmation="same_host", durable_flush=True, create_ms=100, read_mib=0)
    result = dict(baseline, arm="TB", create_ms=105, read_mib=2, freeze_ms=10)
    create, read, freeze = report.compare(baseline, result, ["create_ms", "read_mib", "freeze_ms"])
    assert create["delta"] == 5 and create["delta_pct"] == pytest.approx(5)
    assert read["delta"] == 2 and read["delta_pct"] is None
    assert freeze["baseline"] is freeze["delta"] is freeze["delta_pct"] is None
    cross, = report.compare(baseline, dict(result, durable_flush=False), ["create_ms"])
    assert create["same_flush"] and not cross["same_flush"]
    for field in ("image", "graph", "feedback_sha256", "confirmation"):
        with pytest.raises(ValueError, match="unpaired"):
            list(report.compare(baseline, dict(result, **{field: "different"}), ["create_ms"]))


def test_full_report_requires_complete_controls_and_one_integrated_build(tmp_path, monkeypatch):
    builds = {"M": "v1", "W": "v2"}

    def fake_cell(folder, tables):
        arm = folder.name
        tables["receipts"].append(dict(arm=arm, build=builds[arm], kernel_sha256="kernel"))
        tables["controls"].append(dict(arm=arm, app="ruff"))

    monkeypatch.setattr(report, "validate_cell", fake_cell)
    for arm in builds:
        folder = tmp_path / "cost" / "ruff" / arm
        folder.mkdir(parents=True)
        (folder / "result.json").write_text("{}")
    dest = tmp_path / "test-report"
    with pytest.raises(ValueError, match="mixed integrated"):
        report.report(tmp_path, dest)
    builds["W"] = builds["M"]
    with pytest.raises(ValueError, match="missing cost controls"):
        report.report(tmp_path, dest)
    assert not dest.exists()


def test_only_the_explicit_released_terminal_save_can_lack_a_ram_device():
    def disk(n):
        return dict(root_sources=[dict(role="upper", device=42, inode=n)])

    layer = dict(digest="sha256:" + "a"*64, size=4096)
    row = dict(branch_id="terminal", snapshot_id="s", sandbox_id="guest")
    save = dict(row, kind="SNAPSHOT", ram_layers=[layer], post_seal_io=disk(2), start_ns=1, end_ns=2)
    exit_event = dict(row, kind="RETIRE", start_ns=3, end_ns=4)
    release = dict(row, kind="RELEASE", start_ns=5, end_ns=6)
    events = [save, exit_event, release]
    with pytest.raises(ValueError, match="generation"):
        report.audit_ram(events, {}, waves=True)
    report.audit_ram(events, {}, waves=True, terminal_branch="terminal")
    for invalid in (events[:-1], [save, release], [save, exit_event, dict(release, start_ns=3)],
                    [dict(save, ram_layers=[]), exit_event, release],
                    [dict(save, branch_id="another"), exit_event, release],
                    [dict(save, snapshot_id="previous", start_ns=0), *events]):
        with pytest.raises(ValueError):
            report.audit_ram(invalid, {}, waves=True, terminal_branch="terminal")
