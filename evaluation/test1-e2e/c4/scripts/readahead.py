"""Account once for the same sealed T5 backing across all four restores."""
from hashlib import sha256
import json
from pathlib import Path

from evaluation.workloads.runner.backends import (BATCHED_REPORT_BUILD, FREE_REPORT_BUILD, LIGHT_READ_BUILD,
                                                 LIVE_REPORT_BUILD, NATIVE_RA_BUILD, TAIL_READ_PARENTS)
from evaluation.workloads.runner.events import check
from evaluation.workloads.tasks.c4.shared_reads import DIGEST, GROUP, LABEL
from .memory import MIB, READERS, components


def terminal_windows(name, sha, result, samples):
    """Use actual verification boundaries, without moving the wave barrier."""
    final = [e for e in result["events"] if e["kind"] == "VERIFY" and e["branch_id"].startswith("b")]
    check({e["branch_id"] for e in final} == {*READERS, "b1p0"} and len(final) == 4,
          "missing C4 final verifier")
    spans = dict(all_four=max(e["start_ns"] for e in final),
                 remaining=min(e["end_ns"] for e in final), end=max(e["end_ns"] for e in final))
    check(spans["all_four"] < spans["remaining"] < spans["end"], "no distinct concurrent windows")
    return [dict(variant=name, result_sha256=sha, **r) for r in components(
        samples, result["rollout_start_monotonic_ns"], spans)]


def _row(name, root, cost, peak, d_peak_bytes, windows):
    group = LABEL + "-r1-I" if name == "original" else GROUP
    folder = root / group / "replay" / LABEL / "C"
    raw = (folder / "result.json").read_bytes()
    data = (folder / "monitor/host-timeseries.jsonl").read_bytes()
    check(sha256(raw).hexdigest() == cost["result_sha256"] and
          sha256(data).hexdigest() == peak["series_sha256"], "unmatched C4 result or timeline")
    result = json.loads(raw)
    check(result["graph_id"] == cost["digest"] == DIGEST and result["build_id"] == cost["build"]
          and result["status"] == "PASS" and result["body_direct_io"] and result["effective"]["upper_direct_io"]
          and result["switches"] == {"handoff_mode": "3", "discard_handoff": "Y"}, "different C4 policy")
    events = result["events"]
    first, last = [e for e in events if e["kind"] == "SNAPSHOT"]
    forks = [e for e in events if e["kind"] == "FORK" and e["branch_id"].startswith("b")]
    check(len(forks) == 4 and (first["branch_id"], last["branch_id"]) == ("trunk0", "trunk1"),
          "unexpected C4 branch set")
    source, = (s for s in first["dax"]["capture"]["sources"] if s["slot"] != 0)

    def pages(window):
        entry, = (s for s in window["sources"] if s["identity"] == source["identity"])
        check(not window["enabled"] and entry["before"] == entry["after"]
              and entry["before"]["resident"] * 4096 <= source["bytes"], "altered source observation")
        return entry["before"]["resident"]

    t5 = pages(first["post_exit"])
    t9 = pages(last["post_exit"])
    restored = [pages(e["residency"]) for e in forks]
    ram = sum(p["resident"] for p in last["ram_residency"]) / 256
    check(len(last["ram_residency"]) == 2 and abs(ram - float(cost["ram_mib"])) < 1e-5,
          "RAM backing not fully resident at the second save")
    origin = result["rollout_start_monotonic_ns"]
    start = min(e["start_ns"] for e in forks)
    samples = [json.loads(line) for line in data.splitlines()]
    if windows is not None:
        windows.extend(terminal_windows(name, cost["result_sha256"], result, samples))
    before = max((s for s in samples if s["monotonic_ns"] <= origin + start), key=lambda s: s["monotonic_ns"])
    # These are point samples, not a duration or a measurement of individual files.
    above = [(s["monotonic_ns"] - origin)/1e9 for s in samples
             if origin <= s["monotonic_ns"] <= origin + result["elapsed_ns"] and s["memory_current"] > d_peak_bytes]
    stat = before["memory_stat"]
    ends = [e["end_ns"] for e in events if e["kind"] == "VERIFY" and e["branch_id"] in READERS]
    check(len(ends) == 3, "missing terminal reader")
    return dict(variant=name, result_sha256=cost["result_sha256"], series_sha256=peak["series_sha256"],
                source_after_t5_pages=t5, source_after_t9_pages=t9, restore_min_pages=min(restored),
                restore_max_pages=max(restored), ram_at_t9_mib=ram,
                before_forks_s=(before["monotonic_ns"] - origin)/1e9, first_fork_s=start/1e9,
                before_forks_file_mib=stat["file"]/MIB, before_forks_inactive_mib=stat["inactive_file"]/MIB,
                before_forks_other_file_mib=stat["file"]/MIB - ram - t9/256,
                verify_end_spread_s=(max(ends)-min(ends))/1e9, samples_above_d_peak=len(above),
                first_above_s=above[0] if above else None, last_above_s=above[-1] if above else None)


def backing(control, base, earlier, previous, rows, peaks, windows=None):
    from .verify import checked_tables

    def sample(variant, table):
        peak, = (r for r in table if r["variant"] == variant and r["bound"] == "before")
        return peak

    build = json.loads((base / "manifest.json").read_bytes())["standard_kvm"]["build"]
    check(all(p.is_absolute() for p in (earlier, previous)) and
          build in (NATIVE_RA_BUILD, *TAIL_READ_PARENTS),
          "expected a native readahead trial and its controls")
    first = "shared", earlier, "SDVhpHJd"
    if build == BATCHED_REPORT_BUILD:
        first = "free", earlier, "xAnwZB8T"
        current, parent = "batched", ("live", previous, "pHyXVrZU")
    elif build == LIVE_REPORT_BUILD:
        first = "native", earlier, "xYcqxhTg"
        current, parent = "live", ("free", previous, "xAnwZB8T")
    elif build == FREE_REPORT_BUILD:
        first = "native", earlier, "xYcqxhTg"
        current, parent = "free", ("light", previous, "gOuhHhid")
    elif build == LIGHT_READ_BUILD:
        current, parent = "light", ("native", previous, "xYcqxhTg")
    else:
        current, parent = "native", ("dax", previous, "n8FhoSpj")
    d_peak_bytes = round(rows[0]["peak_gib"] * 2**30)
    output = [_row("original", control, rows[1], sample("I", peaks), d_peak_bytes, windows)]
    for name, root, batch in (first, parent):
        tables = checked_tables(Path(__file__).resolve().parents[1] / "batches" / batch / "rollout")
        old = tables["cost"][-1]
        check(old["recipe"] == rows[-1]["recipe"], "changed C4 backing recipe")
        output.append(_row(name, root, old, sample("shared", tables["peaks"]), d_peak_bytes, windows))
    output.append(_row(current, base, rows[-1], sample("shared", peaks), d_peak_bytes, windows))
    return output


def free_blocks(result):
    """The two T5 children and three T9 descendants each inherit one counter."""
    events = result["events"]
    counts = {e["branch_id"]: e["guest_capabilities"]["checkpoint_small_pages"]
              for e in events if e["kind"] == "VERIFY"}
    check(result["guest_capabilities"][0]["checkpoint_small_pages"] == 0 and
          set(counts) == {"b0p0", "b0p1", "trunk2", "b1p0", "b1p1"} and
          counts["b0p0"] == counts["b0p1"] <= counts["trunk2"] == counts["b1p0"] == counts["b1p1"],
          "different checkpoint counters among siblings")
    previous = 0
    for event in events:
        if event["kind"] != "SNAPSHOT":
            continue
        cut = event["branch_id"]
        total = counts[{"trunk0": "b0p0", "trunk1": "b1p0"}[cut]]
        timing = event["timing"]
        yield dict(cut=cut, inherited_pages=total, small_pages=total-previous,
                   dirty_bytes=timing["ram_dirty_bytes"], discarded_bytes=timing["ram_discarded_bytes"],
                   zeroed_bytes=timing["ram_zeroed_bytes"], exported_bytes=timing["ram_stream_bytes"])
        previous = total


def live_blocks(result):
    """Cumulative per lineage. Repeated reports and inherited work are included."""
    rows = [dict(branch=e["branch_id"], begin_s=e["start_ns"]/1e9, end_s=e["end_ns"]/1e9,
                 live_small_pages=e["guest_capabilities"]["live_small_pages"])
            for e in result["events"] if e["kind"] == "VERIFY"]
    check(result["guest_capabilities"][0]["live_small_pages"] == 0 and
          sorted(r["branch"] for r in rows) == ["b0p0", "b0p1", "b1p0", "b1p1", "trunk2"] and
          all(type(r["live_small_pages"]) is int and r["live_small_pages"] >= 0 for r in rows),
          "invalid live report counters")
    return sorted(rows, key=lambda r: r["branch"])
