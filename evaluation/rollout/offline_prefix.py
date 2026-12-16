"""Compile one sealed cold group into a replay-only oracle TVCache DAG.

Run with --campaign source/campaign.json --from-guide --output DIR to verify
each historical reference and compile the actual matching prefixes. Older
campaigns support a static guide or an explicit --allowlist policy.json.
Replay DIR/campaign.json directly, with the online cache switched off.
"""
import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
import json
from pathlib import Path

from .events import Recorder, canonical, check, identity, load_campaign
from .history import SELECTION, history_commands, history_key
from .replay.tvcache import validate_cache_policy


@dataclass
class PathEvents:
    arrival: dict
    start: dict
    turns: list
    keys: list
    terminal: list


def turn_key(turn, allowed):
    """Only complete, continuable turns with identical shell evidence can share."""
    boundary = turn[-1]["payload"]
    if not boundary["continuable"] or boundary.get("truncated"):
        return None
    commands = []
    for event in turn[1:-1]:
        p = event["payload"]
        if p["command"] not in allowed or p["expected"].get("timed_out"):
            return None
        # Call IDs and model histories are per request, not shell state.
        commands.append([p["command"], p.get("timeout", 180), p["expected"], p.get("feedback_id")])
    return canonical(commands) if commands else None


def read_paths(events, key):
    check(len({e["group_id"] for e in events}) == 1, "expected one cold group")
    branches = defaultdict(list)
    for event in events:
        branch = branches[event["branch_id"]]
        check(event["after"] == ([branch[-1]["event_id"]] if branch else []),
              "expected independent cold paths")
        branch.append(event)
    check(len(branches) >= 2, "expected at least two cold paths")
    paths = {}
    for name, rows in branches.items():
        check([r["kind"] for r in rows[:2]] == ["ARRIVE", "START"]
              and [r["kind"] for r in rows[-3:]] == ["TERMINAL", "VERIFY", "RETIRE"]
              and rows[-3]["payload"].get("sample", True)
              and rows[-2]["payload"]["task_reward"] is not None, "expected verified cold samples")
        turns, turn = [], []
        for event in rows[2:-3]:
            check(event["kind"] in ("MODEL_WAIT", "TOOL", "TURN_END"), "unexpected cold path event")
            turn.append(event)
            if event["kind"] == "TURN_END":
                turns.append(turn)
                turn = []
        paths[name] = PathEvents(rows[0], rows[1], turns, [key(t) for t in turns], rows[-3:])
    return paths


def verify_history(paths, *, schedule=None):
    """Check what each model was shown independently of what it actually did."""
    matches = {}
    previous = None
    check(schedule is None or (schedule == "first-then-three" and len(paths) == 4),
          "invalid reference schedule")
    first = next(iter(paths))
    for name, path in paths.items():
        arrival = path.arrival
        check(arrival["payload"]["arrival_ns"] == 0, "history capture delay in replay schedule")
        check(previous is None or previous.terminal[-1]["seq"] < arrival["seq"],
              "history paths must be sampled one at a time or after a completed reference path")
        if schedule is None or previous is None:
            previous = path
        ref = arrival["payload"].get("reference")
        check(isinstance(ref, dict) and "source_branch_id" in ref, "missing history reference")
        source, count = ref["source_branch_id"], ref.get("turns")
        check(schedule is None or source in (None, first), "sibling used another peer as a source")
        check(type(count) is int and count >= 0, "invalid reference length")
        matched = 0
        if source is None:
            check(count == 0, "missing reference source")
            commands = []
        else:
            check(isinstance(source, str) and source in matches, "reference must use a prior path")
            parent = paths[source]
            check(0 < count <= len(parent.turns) and None not in parent.keys[:count],
                  "invalid or non-reusable reference prefix")
            commands = history_commands(parent.turns[:count])
            for a, b in zip(parent.keys[:count], path.keys):
                if a != b:
                    break
                matched += 1
        check(identity(commands) == ref.get("prefix_sha256"), "reference prefix digest differs")
        matches[name] = dict(source_branch_id=source, turns=count, matched_turns=matched, shared_turns=0)
    return matches


class Compiler:
    def __init__(self, meta, paths):
        self.paths = paths
        self.info = meta["offline_prefix"]
        self.group = next(iter(paths.values())).arrival["group_id"]
        self.rec = Recorder(meta)
        self.ends = {}

    def emit(self, name, kind, payload, turn=None, after=()):
        # Derived events have no measured guest duration. Use the ideal causal
        # timeline here and retain original request timings inside the payload.
        event = dict(group_id=self.group, branch_id=name, kind=kind, payload=payload)
        deps = [*self.rec.state.dependencies(event), *after]
        start = max((self.ends[d] for d in deps), default=0)
        if kind == "ARRIVE":
            start = max(start, payload["arrival_ns"])
        end = start + (payload["observed_wait_ns"] if kind == "MODEL_WAIT" else 0)
        row = self.rec.emit(kind, name, payload, group_id=self.group, turn_id=turn,
                            start_ns=start, end_ns=end, after=after)
        self.ends[row["event_id"]] = end

    def copy(self, event, *, after=(), **extra):
        payload = dict(event["payload"], source_event_id=event["event_id"], **extra)
        self.emit(event["branch_id"], event["kind"], payload, event["turn_id"], after)

    def partition(self, names, depth):
        groups = defaultdict(list)
        for name in names:
            keys = self.paths[name].keys
            key = keys[depth] if depth < len(keys) else None
            # A miss makes the rest of this path private, even if it later
            # issues the same commands as another branch.
            groups[key if key is not None else name].append(name)
        return list(groups.values())

    def subtree(self, names, depth):
        # Stable source order fixes the representative before consulting reward
        # or latency. The owner keeps its original VM across each split.
        owner = names[0]
        path = self.paths[owner]
        while len(names) > 1:
            groups = self.partition(names, depth)
            if len(groups) > 1:
                checkpoint = f"prefix-{len(self.rec.events)}"
                self.info["splits"].append(dict(turn=depth, owner=owner, checkpoint_id=checkpoint, groups=groups))
                if "matches" in self.info:
                    for name in names:
                        self.info["matches"][name]["shared_turns"] = depth
                history = path.turns[depth - 1][-1]["payload"]["history_id"]
                self.emit(owner, "SNAPSHOT", dict(checkpoint_id=checkpoint, purpose="rollout",
                          history_id=history, trigger="offline_prefix"), depth)
                self.subtree(groups[0], depth)
                for peers in groups[1:]:
                    child = peers[0]
                    self.emit(child, "FORK", dict(checkpoint_id=checkpoint, parent_branch_id=owner,
                              parent_turn_id=depth, history_id=history,
                              source_history_id=self.paths[child].turns[depth - 1][-1]["payload"]["history_id"]))
                    self.subtree(peers, depth)
                self.emit(owner, "RELEASE", dict(checkpoint_id=checkpoint))
                return
            ready = self.rec.state.branches[self.group, owner].last
            for peer in names[1:]:
                self.copy(self.paths[peer].turns[depth][0], after=[ready],
                          oracle_prefix_wait=True, prefix_owner=owner)
            for event in path.turns[depth]:
                self.copy(event, **({"oracle_shared": True} if event["kind"] == "TOOL" else {}))
            depth += 1
        for turn in path.turns[depth:]:
            for event in turn:
                self.copy(event)
        for event in path.terminal:
            self.copy(event)

    def run(self):
        for path in self.paths.values():
            self.copy(path.arrival)
        self.info["roots"] = self.partition(self.paths, 0)
        self.info["splits"] = []
        for names in self.info["roots"]:
            self.copy(self.paths[names[0]].start)
            self.subtree(names, 0)
        return self.rec


def compile_campaign(campaign, allowlist, output, *, campaign_id=None, from_guide=False):
    """Write a new immutable campaign without touching the source or running any command."""
    meta, events = load_campaign(campaign)
    check(meta["strategy"] == "cold-grpo" and meta["source"] == "live_llm",
          "expected a live_llm cold-grpo campaign")
    guide = meta.get("guide")
    history = isinstance(guide, dict) and guide.get("mode") == "history"
    if history:
        check(from_guide and allowlist is None, "history capture requires --from-guide")
        # A prompt can be ignored, or two paths can continue identically after
        # the last suggested turn. Only the replayable observations define edges.
        selection = guide.get("selection", "subtrees-v1")
        check(selection in ("subtrees-v1", SELECTION), "unknown history selection")
        paths = read_paths(events, lambda turn: history_key(turn, selection))
        matches = verify_history(paths, schedule=guide.get("schedule"))
        allowlist = dict(guide=guide, references={name: path.arrival["payload"]["reference"]
                                                 for name, path in paths.items()})
    else:
        if from_guide:
            check(allowlist is None and isinstance(guide, dict) and isinstance(guide.get("prefix"), list),
                  "expected a static guide in the source campaign")
            allowlist = dict(deterministic=True, allowed_commands=guide["prefix"])
        validate_cache_policy(allowlist)
        check(set(allowlist) == {"deterministic", "allowed_commands"}, "expected only a deterministic allowlist")
        allowed = set(allowlist["allowed_commands"])
        paths = read_paths(events, lambda turn: turn_key(turn, allowed))
    name = campaign_id or meta["campaign_id"] + "-oracle"
    check(name != meta["campaign_id"], "use a distinct derived campaign ID")
    original_limit = meta["budgets"]["max_snapshots"]
    info = dict(source_campaign_id=meta["campaign_id"], source_events_sha256=meta["events_sha256"],
                source_campaign_sha256=identity(meta), allowlist_sha256=identity(allowlist),
                allowlist_source="history" if history else "guide" if from_guide else "file",
                source_max_snapshots=original_limit, timeline="waits-only",
                original_tools=sum(e["kind"] == "TOOL" for e in events))
    if history:
        info["matches"] = matches
    # Each split adds at least one child. Reserve the upper bound while building,
    # then provision the actual number of checkpoints, including parallel peers.
    derived = dict(meta, strategy="oracle-tvcache", campaign_id=name, offline_prefix=info,
                   budgets=dict(meta["budgets"], max_snapshots=max(original_limit, len(paths) - 1)))
    for key in ("cache_policy", "clock_segments"):
        derived.pop(key, None)
    rec = Compiler(derived, paths).run()
    counts = Counter(e["kind"] for e in rec.events)
    info.update(executed_tools=counts["TOOL"], shared_tools=info["original_tools"] - counts["TOOL"],
                virtual_waits=sum(e["payload"].get("oracle_prefix_wait", False) for e in rec.events),
                snapshots=counts["SNAPSHOT"], forks=counts["FORK"])
    rec.metadata["budgets"]["max_snapshots"] = max(original_limit, counts["SNAPSHOT"])
    output = Path(output)
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    return rec.seal(output)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--campaign", type=Path, required=True)
    policy = parser.add_mutually_exclusive_group(required=True)
    policy.add_argument("--allowlist", type=Path)
    policy.add_argument("--from-guide", action="store_true",
                        help="validate frozen history references or use a legacy static guide")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--campaign-id")
    args = parser.parse_args(argv)
    try:
        allowlist = None if args.from_guide else json.loads(args.allowlist.read_bytes())
        path = compile_campaign(args.campaign, allowlist, args.output,
                                campaign_id=args.campaign_id, from_guide=args.from_guide)
        meta, _ = load_campaign(path)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(dict(campaign=str(path), **meta["offline_prefix"]), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
