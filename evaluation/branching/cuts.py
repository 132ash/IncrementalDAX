"""Join one sealed layer and its physical successors per accepted save.

Event timestamps are replay-relative nanoseconds. Durations are nanoseconds.
Parallel columns use the same "|" order, starting with the restored owner
when present. An empty position means that this VM ran no model tool, e.g.
a natural answer immediately followed by terminal verification.
"""
from pathlib import Path

from evaluation.ablation.analysis.hf_memory import PAGE, inspect_layer
from evaluation.ablation.analysis.hf_next import _handoff
from evaluation.rollout.events import check
from evaluation.rollout.replay import physical_events
from .setup.storage import ram_layer


def _ram(result, save):
    """Read only the newest immutable layer, after the graph has stopped."""
    with ram_layer(Path(result["runtime"]), save) as path:
        counts = inspect_layer(path, None, identities={}, memory_mib=result["memory_mib"])
        size = path.stat().st_size
    return dict(ram_layer_bytes=size, ram_chain_depth=len(save["ram_layers"]),
                payload_bytes=counts["payload_pages"] * PAGE,
                **{k: counts[k] for k in ("layer_sha256", "payload_pages", "zero_payload_pages",
                                         "zero_record_pages")})


def _successor(fork, events, lifetimes, retired):
    sid = fork["sandbox_id"]
    life = lifetimes[sid]
    end = retired[sid]["start_ns"]
    check(life["snapshot_id"] == fork["snapshot_id"] and fork["end_ns"] <= end,
          "restore lifetime differs from checkpoint")
    # A branch name can span multiple physical VMs on nested TVCache paths.
    # Never borrow the next VM's tool or count a probe or verifier instead.
    tools = [e for e in events if e["kind"] == "TOOL" and e["branch_id"] == fork["branch_id"]
             and e["group_id"] == fork["group_id"] and fork["end_ns"] <= e["start_ns"] < end]
    first = min(tools, key=lambda e: e["start_ns"], default=None)
    row = dict(restored_branches=fork["branch_id"], restored_vms=sid, fork_events=fork["event_id"],
               ram_diskseq=fork["ram_backing"]["diskseq"], vm_queue_ns=fork["vm_queue_ns"],
               restore_start_ns=fork["start_ns"], restore_end_ns=fork["end_ns"],
               restore_request_ns=life["restore_request_ns"], reconnect_ns=life["reconnect_ns"],
               executable_ready_ns=life["executable_ready_ns"],
               first_tool_events=None, first_tool_ns=None, first_tool_end_ns=None,
               restore_to_first_tool_ns=None, first_tool_root_read_bytes=None,
               first_tool_root_write_bytes=None)
    if first:
        before, after = first["root_io_before"], first["root_io_after"]
        check(first["end_ns"] <= end and before["diskseq"] == after["diskseq"],
              "first tool crossed a VM or disk boundary")
        row.update(first_tool_events=first["event_id"], first_tool_ns=first["elapsed_ns"],
                   first_tool_end_ns=first["end_ns"],
                   restore_to_first_tool_ns=first["end_ns"] - fork["start_ns"])
        for op in ("read", "write"):
            sectors = after[op + "_sectors"] - before[op + "_sectors"]
            check(sectors >= 0, "reversed first tool disk counters")
            row[f"first_tool_root_{op}_bytes"] = 512 * sectors
    return row


def cut_rows(result):
    """Return one CSV-ready record per checkpoint of a same-point replay."""
    check(result["status"] == "PASS" and result["parent_policy"] == "restore",
          "cut extraction requires a successful same-point replay")
    events = physical_events(result["events"])
    restores = [e for e in events if e["kind"] == "FORK"]
    retired = {e["sandbox_id"]: e for e in events if e["kind"] == "RETIRE"}
    lifetimes = {e["sandbox_id"]: e for e in result["lifecycle"] if e["operation"] == "fork"}
    check(len(lifetimes) == len(restores) == result["physical_restores"]
          and set(lifetimes) == {f["sandbox_id"] for f in restores}, "restore count mismatch")
    rows = []
    for save in sorted((e for e in events if e["kind"] == "SNAPSHOT"), key=lambda e: e["start_ns"]):
        snapshot = save["snapshot_id"]
        owner = save["branch_id"]
        stop = retired[save["sandbox_id"]]
        forks = [f for f in restores if f["snapshot_id"] == snapshot]
        forks.sort(key=lambda f: (f["branch_id"] != owner, f["start_ns"], f["event_id"]))
        check(forks and all(f["parent_branch_id"] == owner and f["parent_turn_id"] == save["turn_id"]
                            and f["sandbox_id"] != save["sandbox_id"]
                            and max(stop["end_ns"], save["end_ns"]) <= f["start_ns"] for f in forks),
              "missing successor or restore before parent exit")
        children = [_successor(f, events, lifetimes, retired) for f in forks]
        parallel = {k: "|".join("" if r[k] is None else str(r[k]) for r in children) for k in children[0]}
        capture = save.get("dax", {}).get("capture", {})
        row = {k: result[k] for k in ("run_id", "events_sha256", "variant")}
        row.update(cut=f'{owner.removeprefix("g0-")}@{save["turn_id"]}', snapshot_event=save["event_id"],
                   snapshot_id=snapshot, checkpoint_id=save["checkpoint_id"], old_parent_vm=save["sandbox_id"],
                   save_start_ns=save["start_ns"], create_ns=save["create_ns"],
                   checkpoint_pause_ns=save["checkpoint_pause_ns"], seal_ns=capture.get("seal_ns"),
                   handoff_ns=capture.get("handoff_ns"), installed_pages=capture.get("installed_pages"),
                   parent_exit_start_ns=stop["start_ns"], parent_exit_end_ns=stop["end_ns"],
                   parent_exit_ns=stop["elapsed_ns"], physical_restores=len(forks),
                   **_handoff(save), **_ram(result, save), **parallel)
        rows.append(row)
    check(len({r["snapshot_id"] for r in rows}) == len(rows)
          and sum(r["physical_restores"] for r in rows) == len(restores), "incomplete cut accounting")
    return rows
