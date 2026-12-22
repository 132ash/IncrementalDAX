"""Diagnostic-only root I/O snapshots, read once in the first restored child.

Each window starts at probe installation or previous thaw. Guest clock time
between freeze return and thaw entry can span snapshot, restore and suspension.
Only the *thaw* phase is known to be after host sealing. The freezing interval
is drain + sync + finish. Function timers nest inside those intervals.

Usage: python -m evaluation.checkpoint.io_probe ROOT DEST
"""
import argparse
import json
from pathlib import Path

from evaluation.workloads.runner.metrics import dump
from evaluation.workloads.runner.events import check
from evaluation.setup.next_build import BUILD

MODULE = BUILD / "probe/next_io.ko"
GUEST = "/opt/asb-input/next_io.ko"
PROC = "/proc/opt19_next_io"
LOAD = f"""
import ctypes, os
libc = ctypes.CDLL(None, use_errno=True)
fd = os.open('/testbed', os.O_RDONLY | os.O_DIRECTORY)
assert os.fstat(fd).st_dev == os.stat('/dev/vdb').st_rdev
with open({GUEST!r}, 'rb') as m:
    if libc.syscall(313, m.fileno(), ('root_fd=%d' % fd).encode(), 0):
        raise OSError(ctypes.get_errno(), 'finit_module next_io')
os.close(fd)
assert open({PROC!r}).readline().split()[:2] == ['cut','0']
print('loaded')
"""

PHASES = ("before", "drain", "sync", "finish", "frozen", "thaw")
FREEZING = PHASES[1:4]
WRITES = ("journal", "marked_meta", "bdev", "file", "unknown_write")
KINDS = (*WRITES, "read", "flush", "other")
CUT = ("generation memory_freeze journal_extents missed_probes_cumulative copied_end "
       "last_copy_to_freeze_ns unlinked unlink_errors fsync_errors overflow no_issue "
       "zero_no_issue outstanding_at_thaw failed_freezes dirty_end_pages wb_end_pages").split()
PHASE = ("elapsed_ns dirty_pages wb_pages start_depth end_depth peak_depth busy_ns depth_ns "
         "peak_writes write_busy_ns write_depth_ns bio_preflush bio_fua commits blocks_logged").split()
CALL = "count total_ns max_ns".split()
BINS = "zero up_to_4k over_4_to_16k over_16_to_64k over_64_to_128k over_128k".split()
COMPLETED_BINS = ["completed_" + k for k in BINS]
RQ = ["issued", "bytes", "max_bytes", *BINS, "meta", "preflush", "fua", "partial", "errors",
      "requeued", "wait_n", "wait_ns", "wait_max_ns", "completed", "service_ns", "service_max_ns",
      "successful", "completed_bytes", "completed_max_bytes", *COMPLETED_BINS]


async def _guest(p, *args):
    result = await p.b.command("exec", p.sid, "--", *args, timeout=60)
    check(not result.get("exit_code") and not result.get("stdout_truncated"),
          "guest I/O probe failed or truncated " + str(result.get("stderr", ""))[-240:])
    return result["stdout"].strip()


async def load(p, blocks=False, *, module=MODULE):
    await p.b.command("upload", p.sid, module, GUEST)
    script = LOAD.replace("root_fd=%d", "root_fd=%d blocks=1") if blocks else LOAD
    check(await _guest(p, "python3", "-IBS", "-c", script) == "loaded", "missing I/O probe")


async def read(p):
    return parse(await _guest(p, "cat", PROC))


BLOCKS = ("generation map_bytes full_pages unique_blocks repeat_writes before_then_freeze_writes "
          "before_then_freeze_blocks untracked_pages unaligned_bytes after_cut_bytes "
          "before_pages freeze_pages").split()
BLOCK_PHASES = ("unknown", "before", "freeze", "both")


async def read_blocks(p, pages):
    """Join by guest sector only. Return summary, with repeats counting extra writes."""
    sectors = [r.get("source_sector") if r.get("source_sector") is not None
               else r.get("sector") for r in pages]
    stats = None
    for start in range(0, max(1, len(pages)), 1024):
        batch = sectors[start:start+1024]
        script = f"""
import os
header=open({PROC!r}).readlines()[1].split()
assert header[0]=='blocks'
generation,limit=map(int,header[1:3])
fd=os.open('/proc/opt19_next_blocks', os.O_RDONLY)
def sample(s):
    if s is None or s<0 or s%8 or s//8>=limit or generation not in range(1,5):
        return '0'
    return str((os.pread(fd,1,s//8)[0] >> (2*(generation-1))) & 3)
print(*header[1:])
print(''.join(map(sample,{batch!r})))
os.close(fd)
"""
        header, _, states = (await _guest(p, "python3", "-IBS", "-c", script)).partition("\n")
        current = block_fields(header.split())
        check((stats is None or stats == current) and len(states) == len(batch)
              and set(states) <= set("0123"), "inconsistent frozen block map")
        stats = current
        for i, state in enumerate(states, start):
            pages[i]["block_phase"] = BLOCK_PHASES[int(state)]
    stats.update(sample_pages=len(pages), no_sector=sectors.count(None))
    for state in BLOCK_PHASES:
        stats["sample_" + state] = sum(r["block_phase"] == state for r in pages)
    return stats


def block_fields(tokens):
    b = fields(BLOCKS, tokens)
    check(b["generation"] and b["full_pages"] == b["before_pages"] + b["freeze_pages"]
          == b["unique_blocks"] + b["repeat_writes"] + b["untracked_pages"]
          and b["before_then_freeze_blocks"] <= b["before_then_freeze_writes"]
          <= b["repeat_writes"], "inconsistent block map")
    return b


def fields(keys, tokens):
    values = dict(zip(keys, map(int, tokens), strict=True))
    check(all(value >= 0 or key == "last_copy_to_freeze_ns" and value == -1
              for key, value in values.items()), "negative counter")
    return values


def parse(text):
    header, *body = (line.split() for line in text.splitlines())
    check(header and header[0] == "cut", "invalid guest I/O header")
    result = fields(CUT, header[1:])
    phases = result["phases"] = {}
    for tag, phase, *values in body:
        if tag == "blocks":
            b = block_fields([phase, *values])
            check("blocks" not in result and b["generation"] == result["generation"],
                  "wrong block generation")
            result["blocks"] = b
            continue
        if tag == "phase":
            check(phase not in phases, "duplicate phase")
            phases[phase] = dict(fields(PHASE, values), calls={}, requests={})
            continue
        check(tag in ("rq", "call") and phase in phases and values, "unexpected guest I/O line")
        group = phases[phase]["requests" if tag == "rq" else "calls"]
        name, *tokens = values
        check(name not in group, "duplicate trace group")
        group[name] = fields(RQ if tag == "rq" else CALL, tokens)
    validate(result)
    return result


def validate(result):
    check(result["generation"] > 0 and set(result["phases"]) == set(PHASES),
          "missing frozen generation")
    check((result["last_copy_to_freeze_ns"] < 0) == (result["copied_end"] == 0),
          "invalid last write timestamp")
    depth = unknown = 0
    for name in PHASES:
        s = result["phases"][name]
        check(s["start_depth"] == depth and s["peak_depth"] >= max(depth, s["end_depth"])
              and s["peak_writes"] <= s["peak_depth"]
              and s["write_busy_ns"] <= s["busy_ns"] <= s["elapsed_ns"]
              and s["busy_ns"] <= s["depth_ns"] <= s["elapsed_ns"] * s["peak_depth"]
              and s["write_busy_ns"] <= s["write_depth_ns"] <= s["depth_ns"],
              "inconsistent depth or busy time")
        depth = s["end_depth"]
        for kind, row in s["requests"].items():
            check(kind in KINDS and row["issued"] == sum(row[k] for k in BINS)
                  and row["max_bytes"] <= row["bytes"] <= row["issued"] * row["max_bytes"]
                  and row["wait_n"] <= row["issued"]
                  and row["completed"] + row["requeued"] <= row["issued"]
                  and row["successful"] == sum(row[k] for k in COMPLETED_BINS) <= row["completed"]
                  and row["completed_max_bytes"] <= row["completed_bytes"] <= row["bytes"]
                  and row["completed_max_bytes"] <= row["max_bytes"]
                  and all(row["completed_" + k] <= row[k] for k in BINS)
                  and row["wait_max_ns"] <= row["wait_ns"]
                  and row["service_max_ns"] <= row["service_ns"],
                  "inconsistent request counters")
            unknown += row["issued"] - row["completed"] - row["requeued"]
    check(unknown == result["overflow"] + depth and depth == result["outstanding_at_thaw"],
          "unaccounted requests")
    if "blocks" in result:
        b = result["blocks"]
        check(b["generation"] == result["generation"] and b == block_fields(b[k] for k in BLOCKS),
              "wrong block generation or counters")
        completed = sum(r["completed_bytes"] for s in result["phases"].values()
                        for k, r in s["requests"].items() if k in WRITES)
        check(completed == b["full_pages"] * 4096 + b["unaligned_bytes"] + b["after_cut_bytes"],
              "incomplete successful blocks")


def tables(case, branch, cut):
    validate(cut)
    key = dict(case=case, branch=branch, generation=cut["generation"])
    stages, requests, calls = [], [], []
    summary = dict(key, **{field: cut[field] for field in CUT if field != "generation"})
    if summary["last_copy_to_freeze_ns"] == -1:
        summary["last_copy_to_freeze_ns"] = None
    for name in PHASES:
        s = cut["phases"][name]
        group = s["requests"]
        row = dict(key, phase=name, **{k: s[k] for k in PHASE})
        row["mean_depth"] = s["depth_ns"] / s["elapsed_ns"] if s["elapsed_ns"] else None
        for kind in KINDS:
            value = group.get(kind)
            row[kind + "_bytes"] = value["bytes"] if value else 0
            row["completed_" + kind + "_bytes"] = value["completed_bytes"] if value else 0
            if value:
                requests.append(dict(key, phase=name, kind=kind, **value))
        row["flushes"] = group.get("flush", {}).get("issued", 0)
        for metric in ("bytes", "issued", "completed", "requeued", "wait_n", "wait_ns", "service_ns",
                       "successful", "completed_bytes", *COMPLETED_BINS):
            row["write_" + metric] = sum(group[k][metric] for k in WRITES if k in group)
        stages.append(row)
        for fn, data in s["calls"].items():
            calls.append(dict(key, phase=name, function=fn, **data))
    frozen = [row for row in stages if row["phase"] in FREEZING]
    for field in ("elapsed_ns", "busy_ns", "write_busy_ns", "write_depth_ns", "write_bytes",
                  "write_issued", "write_completed", "write_wait_n", "write_wait_ns",
                  "write_service_ns", "flushes", "read_bytes", *(kind + "_bytes" for kind in WRITES),
                  "write_requeued", "write_successful", "write_completed_bytes",
                  *("write_" + k for k in COMPLETED_BINS),
                  *("completed_" + kind + "_bytes" for kind in (*WRITES, "read"))):
        summary["freeze_" + field] = sum(s[field] for s in frozen)
    summary["freeze_peak_writes"] = max(s["peak_writes"] for s in frozen)
    summary["freeze_dirty_pages"] = frozen[0]["dirty_pages"]
    summary["freeze_wb_pages"] = frozen[0]["wb_pages"]
    summary["sync_ns"] = frozen[1]["elapsed_ns"]
    summary["rq_errors"] = sum(row["errors"] for row in requests)
    summary["requeued"] = sum(row["requeued"] for row in requests)
    return summary, stages, requests, calls


def capture_metrics(capture):
    """Host layer sizes are separate from guest dispatch and physical I/O.

    The mutable OverlayBD upper has one 4096-byte header per file and 16-byte
    DiskSegmentMapping entries (lsmt/format.rs). These cover the entire cut.
    The block-index build and freeze-window write counter have different scopes.
    """
    upper = capture["previous_upper"]
    data, index = (upper[part]["bytes"] - 4096 for part in ("data", "index"))
    check(min(data, index) >= 0 and index % 16 == 0, "unexpected upper layout")
    return dict(guest_freeze_ioctl_ns=capture["stages"]["freeze_ioctl_ns"],
                native_freeze_write_bytes=capture["freeze_end"] - capture["freeze_start"],
                upper_data_bytes=data, upper_index_bytes=index, upper_index_records=index // 16,
                block_index_build_bytes=capture["block_index"]["build"]["written_bytes"])


def export(root, dest):
    """Reduce private receipts. Require the two matching, ordered saves per app."""
    root, dest = Path(root), Path(dest)
    cuts, phases, requests, calls, blocks = [], [], [], [], []
    for path in sorted(root.rglob("result.json")):
        receipt = json.loads(path.read_bytes())
        if "next_io" not in receipt:
            continue
        check(receipt["status"] == "PASS" and receipt["service_cleanup"]["verified"],
              "invalid guest I/O receipt")
        snapshots = [e for e in receipt["events"] if e["kind"] == "SNAPSHOT"]
        evidence = receipt["next_io"]
        check(len(snapshots) == len(evidence) == 2
              and {e["branch_id"] for e in snapshots} == set(evidence),
              "missing or duplicate guest I/O snapshot")
        case = str(path.parent.relative_to(root)) if path.parent != root else root.name
        for gen, e in enumerate(snapshots, 1):
            branch = e["branch_id"]
            cut = evidence[branch]
            check(cut["generation"] == gen, "stale inherited frozen generation")
            summary, rows, groups, timers = tables(case, branch, cut)
            summary.update(capture_metrics(e["dax"]["capture"]))
            if "blocks" in cut:
                samples = receipt["next_samples"][branch]
                stats = samples["blocks"]
                pages = samples["pages"]
                check(all(stats[k] == v for k, v in cut["blocks"].items())
                      and stats["sample_pages"] == len(pages)
                      and all(stats["sample_" + state] == sum(p["block_phase"] == state for p in pages)
                              for state in BLOCK_PHASES), "inconsistent block sample evidence")
                blocks.append(dict(case=case, branch=branch, **stats))
            cuts.append(summary)
            phases.extend(rows)
            requests.extend(groups)
            calls.extend(timers)
    check(cuts, "no guest I/O receipts")
    dest.mkdir(parents=True, exist_ok=True)
    for name, rows in (("next_io", cuts), ("next_phases", phases), ("next_requests", requests),
                       ("next_calls", calls), ("next_blocks", blocks)):
        dump(dest / (name + ".csv"), rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("dest", type=Path)
    args = parser.parse_args()
    export(args.root, args.dest)
