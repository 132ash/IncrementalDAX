"""Keep physical parent replacement separate from the immutable logical DAG."""
from collections import defaultdict

from ..events import check

RESTORABLE = ("oracle-tvcache", "bpo", "beam-search")


def _only(rows, kind):
    matches = [e for e in rows if e["kind"] == kind]
    check(len(matches) == 1, f"expected one {kind}")
    return matches[0]


def _beam_score(meta, rows):
    """Count passes, never a weighted rank or a final verifier outcome."""
    actual = [e["payload"] for e in rows if e["kind"] == "SCORE"]
    check(actual and all(p.get("source") == "stage_probe" and p.get("command")
                         and type(p.get("score")) is int and p["score"] in (0, 1) for p in actual),
          "missing stage score")
    count = sum(p["score"] for p in actual)
    if "stage_checks" in meta:
        expected = [(p["id"], p["command"]) for p in meta["stage_checks"]]
        check(len({k for k, _ in expected}) == len(expected)
              and [(p.get("check_id"), p["command"]) for p in actual] == expected
              and (actual[-1].get("passed"), actual[-1].get("total")) == (count, len(expected)),
              "wrong public stage checks or pass count")
    else:
        check(len(actual) == 1 and "check_id" not in actual[0], "missing stage check definitions")
    return count


def check_restore_graph(meta, events):
    """Preflight causal barriers and decisions before starting any physical VM.

    The v2 validator already checks branch-local order, checkpoint ownership,
    history, release and turn bounds. Source order alone is not a barrier.
    """
    strategy = meta["strategy"]
    check(strategy in RESTORABLE, "parent restore requires offline TVCache, BPO or beam-search")
    saves = [e for e in events if e["kind"] == "SNAPSHOT"]
    check(all(e["payload"]["purpose"] == "rollout" for e in saves), "expected rollout checkpoints")
    if strategy == "oracle-tvcache":
        return
    check(len({e["group_id"] for e in events}) == 1 and meta["budgets"]["max_live_vms"] >= 4,
          "expected one four-way group")
    branches = defaultdict(list)
    waves = defaultdict(list)
    prior = {}
    for e in events:
        name = e["branch_id"]
        branches[name].append(e)
        if e["kind"] in ("START", "FORK"):
            waves[e["payload"].get("checkpoint_id")].append(e)
        # Keep just decision barriers. A long suffix should not require a
        # quadratic transitive closure over every tool and model event.
        deps = set()
        for dep in e["after"]:
            deps.update(prior[dep])
        if e["kind"] in ("SCORE", "SELECT", "RETIRE", "VERIFY", "PRUNE"):
            deps.add(e["event_id"])
        prior[e["event_id"]] = deps

    if strategy == "bpo":
        save = _only(events, "SNAPSHOT")
        trunk, checkpoint = save["branch_id"], save["payload"]["checkpoint_id"]
        rows = branches[trunk]
        chosen = _only(events, "SELECT")
        retired = _only(rows, "RETIRE")
        check(_only(events, "START")["branch_id"] == trunk and save["turn_id"] == meta["branch_turn"]
              and chosen["branch_id"] == trunk and chosen["payload"].get("rule") == "decision_boundary"
              and chosen["payload"].get("checkpoints") == [checkpoint]
              and _only(rows, "VERIFY")["event_id"] in prior[retired["event_id"]]
              and retired["event_id"] in prior[chosen["event_id"]]
              and len(waves[checkpoint]) == 3 and len(branches) == 4
              and all(chosen["event_id"] in prior[f["event_id"]] for f in waves[checkpoint]),
              "BPO requires trunk verification and exit before all three forks")
        for rows in branches.values():
            _only(rows, "VERIFY")
        return

    limits = meta["budgets"]
    check(limits["width"] == 1 and limits["fanout"] == 4 and 1 <= limits["depth"] <= 8
          and meta.get("complete_leaves", True), "expected four-way beam with completed leaves")
    previous = None
    for level, save in enumerate([*saves, None], 1):
        check(level <= limits["depth"], "beam exceeded depth")
        wave = waves[previous["payload"]["checkpoint_id"] if previous else None]
        check(len(wave) == 4, "expected four candidates per beam level")
        ranking, barriers, pruned = [], set(), []
        for launch in wave:
            name = launch["branch_id"]
            rows = branches[name]
            if previous:
                end = _only(branches[previous["branch_id"]], "RETIRE")
                check(end["event_id"] in prior[launch["event_id"]], "beam fork before winner exit")
            if any(e["kind"] == "TERMINAL" for e in rows):
                _only(rows, "VERIFY")
                check(not any(e["kind"] in ("SCORE", "PRUNE", "SELECT", "SNAPSHOT") for e in rows),
                      "terminal was ranked")
                barriers.add(_only(rows, "RETIRE")["event_id"])
                continue
            turn = _only(rows, "TURN_END")
            check(level < limits["depth"] and turn["payload"]["continuable"],
                  "non-continuable beam candidate")
            # TraceState also supports initial probes for other strategies.
            # A stage score here must observe this candidate's completed turn.
            check(all(turn["seq"] < e["seq"] for e in rows if e["kind"] == "SCORE"),
                  "beam score before candidate turn")
            score = _beam_score(meta, rows)
            key = int(name.rsplit("-r", 1)[-1]) if "stage_checks" in meta else name
            ranking.append((-score, key, name))
            barriers.update(e["event_id"] for e in rows if e["kind"] == "SCORE")
            pruned.extend(e for e in rows if e["kind"] == "PRUNE")
        check(bool(ranking) == bool(save), "missing or extra beam winner")
        if save:
            winner = min(ranking)[2]
            choices = [e for _, _, name in ranking for e in branches[name] if e["kind"] == "SELECT"]
            tie = "branch_number" if "stage_checks" in meta else "branch_id"
            losers = {n for _, _, n in ranking} - {winner}
            check(len(choices) == 2 and all(e["branch_id"] == winner for e in choices)
                  and choices[0]["payload"] == dict(rule="top-b", tie_break=tie, selected=[winner])
                  and choices[1]["payload"] == dict(rule="retain", depth=level)
                  and save["branch_id"] == winner and save["turn_id"] == level
                  and save["payload"].get("trigger") == "top-b"
                  and {e["branch_id"] for e in pruned} == losers
                  and all(e["payload"] == dict(rule="top-b", depth=level) for e in pruned),
                  "wrong beam selection or pruning")
            check(all(barriers <= prior[e["event_id"]] for e in [*pruned, choices[0]])
                  and all(_only(branches[n], "RETIRE")["event_id"] in prior[choices[0]["event_id"]]
                          for n in losers)
                  and choices[1]["event_id"] in prior[save["event_id"]],
                  "beam decision before candidate results")
        previous = save


def restore_schedule(events, strategy="oracle-tvcache"):
    """Restore only owners with a continuation in the same logical branch.

    The original FORKs retain their dependencies. TVCache siblings can launch
    alongside the owner. BPO siblings wait for the restored trunk to exit.
    Beam already records the winner exit and every successor explicitly.
    """
    if strategy == "beam-search":
        yield from events
        return
    owners = {}
    ids = {e["event_id"] for e in events}
    for e in events:
        branch = (e["group_id"], e["branch_id"])
        after = [owners.get((dep, branch), dep) for dep in e["after"]]
        yield dict(e, after=after) if after != e["after"] else e
        if e["kind"] != "SNAPSHOT" or e["payload"]["purpose"] != "rollout":
            continue
        cut = e["event_id"]
        restore = cut + ":restore"
        check(restore not in ids and cut + ":retire" not in ids, "parent event ID collision")
        owners[cut, branch] = restore
        yield dict(e, kind="FORK", event_id=restore, after=[cut], parent_cut=cut,
                   payload=dict(checkpoint_id=e["payload"]["checkpoint_id"],
                                parent_branch_id=e["branch_id"], parent_turn_id=e["turn_id"]))


def physical_events(events):
    """Include old VM exits and owner restores in dependency order."""
    rows = []
    for row in events:
        rows.append(row)
        for field in ("parent_retire", "parent_restore"):
            if field in row:
                rows.append(row[field])
    return rows


def _parallel(rows, earliest):
    check(rows and all(e["start_ns"] >= earliest and e["vm_queue_ns"] >= 0 for e in rows)
          and max(e["start_ns"] + e["vm_queue_ns"] for e in rows) < min(e["end_ns"] for e in rows),
          "VM allocation wave did not run concurrently")


def audit_replacements(result, strategy):
    """Check observed physical VM identities, phases, overlap and release."""
    policy = result.get("parent_policy", "resume")
    replace = policy == "restore"
    check(policy == "resume" or (replace and strategy in RESTORABLE), "invalid parent policy")
    events = result["events"]
    beam = strategy == "beam-search"
    for pos, save in enumerate(events):
        expected = replace and save["kind"] == "SNAPSHOT" and not beam
        check(("parent_retire" in save) == ("parent_restore" in save) == expected,
              "missing or unexpected parent replacement")
        if not replace or save["kind"] != "SNAPSHOT":
            continue
        owner = [e for e in events[pos+1:] if e["branch_id"] == save["branch_id"]
                 and e["group_id"] == save["group_id"]]
        siblings = [e for e in events if e["kind"] == "FORK" and e["snapshot_id"] == save["snapshot_id"]]
        check(siblings and all(e["checkpoint_id"] == save["checkpoint_id"]
              and e["parent_branch_id"] == save["branch_id"] and e["parent_turn_id"] == save["turn_id"]
              and e["sandbox_id"] != save["sandbox_id"] for e in siblings), "wrong restore parent")
        if beam:
            end = _only(owner, "RETIRE")
            check(owner[0] is end and end["sandbox_id"] == save["sandbox_id"]
                  and save["end_ns"] <= end["start_ns"] and len(siblings) == 4,
                  "expected winner exit and four beam restores")
            _parallel(siblings, end["end_ns"])
            continue
        exit_row, new = save["parent_retire"], save["parent_restore"]
        for row, kind, suffix in ((exit_row, "RETIRE", ":retire"), (new, "FORK", ":restore")):
            check(row["kind"] == kind and row["status"] == "PASS"
                  and row["event_id"] == save["event_id"] + suffix
                  and all(row[k] == save[k] for k in ("group_id", "branch_id", "turn_id", "run_id"))
                  and row["elapsed_ns"] == row["end_ns"] - row["start_ns"] >= 0,
                  "invalid parent operation")
        check(exit_row["sandbox_id"] == save["sandbox_id"] != new["sandbox_id"]
              and new["checkpoint_id"] == save["checkpoint_id"] and new["snapshot_id"] == save["snapshot_id"]
              and new["parent_branch_id"] == save["branch_id"] and new["parent_turn_id"] == save["turn_id"],
              "wrong parent VM or snapshot")
        check(save["start_ns"] + save.get("checkpoint_pause_ns", 0) <= exit_row["start_ns"]
              <= exit_row["end_ns"] <= save["end_ns"] <= new["start_ns"]
              and owner and new["end_ns"] <= owner[0]["start_ns"], "wrong parent replacement order")
        if strategy == "bpo":
            verify, end = _only(owner, "VERIFY"), _only(owner, "RETIRE")
            select = _only(owner, "SELECT")
            check(len(siblings) == 3 and new["sandbox_id"] == end["sandbox_id"]
                  and new["end_ns"] <= verify["start_ns"] <= verify["end_ns"] <= end["start_ns"]
                  and end["end_ns"] <= select["start_ns"], "wrong BPO trunk lifecycle")
            _parallel(siblings, select["end_ns"])
        else:
            _parallel([new, *siblings], save["end_ns"])
    if not replace:
        return
    if beam:
        _parallel([e for e in events if e["kind"] == "START"], 0)
    expanded = physical_events(events)
    forks = [e for e in expanded if e["kind"] == "FORK"]
    births = [e["sandbox_id"] for e in expanded if e["kind"] in ("START", "FORK")]
    retired = {e["sandbox_id"]: e["end_ns"] for e in expanded if e["kind"] == "RETIRE"}
    released = {e["snapshot_id"]: e["start_ns"] for e in events if e["kind"] == "RELEASE"}
    check(len(births) == len(set(births)) and set(births) == retired.keys()
          and len(forks) == result["physical_restores"]
          and all(f["snapshot_id"] in released and f["end_ns"] <= retired[f["sandbox_id"]]
                  <= released[f["snapshot_id"]] for f in forks), "wrong restore count, exit or release")
