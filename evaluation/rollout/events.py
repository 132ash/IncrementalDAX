"""The trace v2 wire format. No shell, network or model calls at import/read time."""
from collections import defaultdict
from dataclasses import dataclass, field
from hashlib import sha256
import json
from pathlib import Path
import re
import time

from .backends import A_DEFAULTS, a_options, require_upstream
from .feedback_policy import POLICIES, FIELDS, presentation

KINDS = ("ARRIVE START MODEL_WAIT TOOL TURN_END SNAPSHOT FORK SELECT SCORE PRUNE "
         "TERMINAL VERIFY RETIRE RELEASE").split()
STRATEGIES = ("cold-grpo", "setup-prefix", "branch-uniform", "beam-search", "mcts", "cluster-mix",
              "bpo", "oracle-tvcache")
HEADER = "event_id seq group_id branch_id turn_id kind after start_ns end_ns payload".split()
PRIVATE = {"api_key", "authorization", "reasoning_content", "encrypted_content", "access_token",
           "raw_response", "snapshot_handle", "session_state", "password"}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
                      allow_nan=False).encode()


def identity(value):
    """Small stable identifier for input pairing and resume, outside the timed path."""
    return sha256(canonical(value)).hexdigest()


def feedback_bytes(result):
    return (f"exit_code={result['exit_code']}\nstdout:\n{result['stdout']}\nstderr:\n{result['stderr']}").encode()


MARKER = b"\n...[truncated]...\n"


def visible_ranges(size, limit):
    n = min(size, max(0, limit - len(MARKER)))
    return n // 2, size - (n - n // 2)


def feedback(result, limit=4096):
    """Exactly the bounded UTF-8 observation sent to the next model request."""
    data = feedback_bytes(result)
    if len(data) <= limit and not any(result.get(k + "_truncated") for k in ("stdout", "stderr")):
        return data.decode()
    head, tail = visible_ranges(len(data), limit)
    return (data[:head] + MARKER[:limit] + data[tail:]).decode("utf8", "ignore")


def observation(result):
    """Compare the model-visible bytes, status and original lengths without saving output."""
    evidence = dict(exit_code=result["exit_code"], signal=result.get("signal"),
                    timed_out=result.get("timed_out", False))
    if "shell_state_id" in result:
        state = result["shell_state_id"]
        check(isinstance(state, str) and re.fullmatch("[a-f0-9]{64}", state), "invalid shell state")
        evidence["shell_state_id"] = state
    for stream in ("stdout", "stderr"):
        data = result[stream].encode()
        evidence[stream + "_bytes"] = result.get(stream + "_bytes", len(data))
        evidence[stream + "_truncated"] = result.get(stream + "_truncated", False)
        evidence[stream + "_visible"] = sha256(data).hexdigest()
    return evidence


def execution_matches(expected, actual):
    """An exploratory command may have a recorded nonzero exit."""
    return (actual.get("exit_code") == expected["exit_code"] and
            "signal" in actual and actual["signal"] == expected["signal"] and
            actual.get("timed_out") == expected.get("timed_out", False))


def semantic_evidence(result, limit):
    """Only register an alternative comparison when a declared field was present."""
    size = len(feedback_bytes(result))
    clipped = size > limit or any(result.get(k + "_truncated") for k in ("stdout", "stderr"))
    fields, streams = presentation(result, visible_ranges(size, limit) if clipped else None)
    if not fields:
        return {}
    status = [result["exit_code"], result.get("signal"), result.get("timed_out", False)]
    lengths = [[result.get(k + "_truncated", False), result.get(k + "_bytes", len(result[k].encode()))]
               for k in ("stdout", "stderr")] if clipped else None
    return dict(normalized_fields=fields, semantic_feedback_id=identity([status, lengths, streams]))


def check(condition, reason):
    if not condition:
        raise ValueError(reason)


def number(value, name):
    check(type(value) is int and value >= 0, "invalid or missing " + name)
    return value


def identifier(value, name):
    check(isinstance(value, str) and value.strip(), "invalid or missing " + name)
    return value


def check_public(obj):
    if isinstance(obj, dict):
        for name, value in obj.items():
            check(name.lower() not in PRIVATE, "private field in trace: " + name)
            check_public(value)
    elif isinstance(obj, list):
        for value in obj:
            check_public(value)


def wait_components(payload):
    wait = number(payload.get("observed_wait_ns"), "observed_wait_ns")
    attempts = payload.get("attempts")
    check(isinstance(attempts, list), "missing request attempts")
    previous = request = 0
    for attempt in attempts:
        start = number(attempt.get("start_ns"), "attempt start_ns")
        end = number(attempt.get("end_ns"), "attempt end_ns")
        check(previous <= start <= end, "overlapping or reversed attempts")
        request += end - start
        previous = end
    queue = number(payload.get("queue_ns", 0), "queue_ns")
    backoff = number(payload.get("backoff_ns", 0), "backoff_ns")
    residual = wait - request - queue - backoff
    check(residual >= 0, "request timeline exceeds observed wait")
    if "ready_ns" in payload or "decision_ns" in payload:
        ready = number(payload.get("ready_ns"), "ready_ns")
        decision = number(payload.get("decision_ns"), "decision_ns")
        check(decision - ready == wait, "decision time differs from observed wait")
        if attempts:
            check(ready <= attempts[0]["start_ns"] and previous <= decision,
                  "request outside decision interval")
    return dict(request_ns=request, queue_ns=queue, backoff_ns=backoff, processing_ns=residual)


@dataclass
class Branch:
    phase: str = "new"
    turn: int = 0
    tools: int = 0
    pending: list = field(default_factory=list)
    returned: list = field(default_factory=list)
    history: str = ""
    last: str = ""
    checkpoints: set = field(default_factory=set)
    verified: bool = False
    prefix_owner: str = ""


@dataclass
class Snapshot:
    owner: str
    turn: int
    history: str
    tools: int
    event: str
    purpose: str
    users: set = field(default_factory=set)


class TraceState:
    """One transition function for capture and preflight. Validate before allocating VMs."""
    def __init__(self, metadata):
        check_public(metadata)
        self.feedback_policy = metadata.get("feedback_policy", "strict")
        check(self.feedback_policy in POLICIES, "unsupported feedback policy")
        if "output_guidance" in metadata:
            check(metadata["output_guidance"] in ("reproducible-v1", "reproducible-v2"),
                  "unsupported output guidance")
        require_upstream(metadata.get("backend"))
        if "sampling_a_settings" in metadata:
            settings = metadata["sampling_a_settings"]
            check(isinstance(settings, dict) and settings.keys() == A_DEFAULTS.keys(),
                  "incomplete A settings in capture")
            a_options(settings)
            identifier(metadata.get("sampling_config_id"), "sampling_config_id")
        if "sampling_cold" in metadata:
            check(type(metadata["sampling_cold"]) is bool, "invalid sampling cache state")
        for name in ("campaign_id", "task_id", "build_id"):
            identifier(metadata.get(name), name)
        check(metadata.get("source") in ("fixture", "live_llm"), "unsupported source")
        self.imported = "input_trace_sha256" in metadata
        if self.imported:
            check(metadata["source"] == "fixture" and isinstance(metadata["input_trace_sha256"], str)
                  and re.fullmatch("[0-9a-f]{64}", metadata["input_trace_sha256"]), "invalid input trace digest")
        if metadata["source"] == "live_llm":
            check(not metadata["build_id"].startswith("fixture"), "fixture is not an upstream sample")
        self.strategy = metadata.get("strategy")
        check(self.strategy in STRATEGIES, "unsupported strategy")
        if self.strategy == "bpo":
            self.branch_turn = number(metadata.get("branch_turn"), "branch_turn")
            check(self.branch_turn > 0, "invalid BPO cut")
        if self.strategy == "oracle-tvcache":
            prefix = metadata.get("offline_prefix")
            check(metadata["source"] == "live_llm" and isinstance(prefix, dict)
                  and all(re.fullmatch("[a-f0-9]{64}", str(prefix.get(k)))
                          for k in ("source_events_sha256", "allowlist_sha256")),
                  "missing offline prefix provenance")
            identifier(prefix.get("source_campaign_id"), "source_campaign_id")
        for option in ("repo_guidance", "complete_leaves"):
            check(type(metadata.get(option, False)) is bool, "invalid " + option)
        check(not metadata.get("complete_leaves") or self.strategy in ("beam-search", "mcts"),
              "leaf completion requires a search strategy")
        if "beam_schedule" in metadata:
            check(self.strategy == "beam-search" and metadata["beam_schedule"] == "bounded-waves-v1",
                  "unsupported beam schedule")
        image = metadata.get("image", {})
        check(image.get("digest_type") == "manifest" and
              re.fullmatch(r"sha256:[a-f0-9]{64}", image.get("digest", "")), "manifest digest required")
        ref = identifier(image.get("reference"), "image reference")
        check("@" not in ref or ref.endswith("@" + image["digest"]), "image reference differs")
        for key in ("memory_mib", "vcpu"):
            check(number(metadata.get("resources", {}).get(key), key) > 0, key)
        self.limits = metadata.get("budgets", {})
        for key in ("max_turns", "max_tools", "max_live_vms", "max_snapshots"):
            if key in ("max_turns", "max_tools") and key in self.limits and self.limits[key] is None:
                continue
            value = number(self.limits.get(key), key)
            check(value or key in ("max_snapshots", "max_tools"), "empty budget " + key)
        if self.limits.get("wall_seconds") is not None:
            check(number(self.limits["wall_seconds"], "wall_seconds") > 0, "empty wall budget")
        self.branches = defaultdict(Branch)
        self.snapshots = {}
        self.used = set()
        self.events = set()
        self.requests = set()
        self.live = 0
        self.terminal = 0

    def within_path_limits(self, branch, *, next_turn=False):
        turns, tools = self.limits["max_turns"], self.limits["max_tools"]
        return ((turns is None or branch.turn + int(next_turn) <= turns)
                and (tools is None or branch.tools + int(next_turn) <= tools))

    def dependencies(self, event):
        group, branch = event["group_id"], event["branch_id"]
        previous = self.branches[group, branch].last
        after = [previous] if previous else []
        if event["kind"] in ("FORK", "RELEASE"):
            snap = self.snapshots.get((group, event["payload"].get("checkpoint_id")))
            check(snap, "missing, released or foreign snapshot")
            after.append(snap.event)
            if event["kind"] == "RELEASE":
                for user in sorted(snap.users):
                    child = self.branches[group, user]
                    check(child.phase == "retired", "snapshot still in use")
                    after.append(child.last)
        return list(dict.fromkeys(after))

    def consume(self, e):
        check(set(e) == set(HEADER), "invalid event header")
        eid = identifier(e["event_id"], "event_id")
        check(eid not in self.events and number(e["seq"], "seq") == len(self.events), "duplicate or missing event")
        group = identifier(e["group_id"], "group_id")
        name = identifier(e["branch_id"], "branch_id")
        p, kind, turn = e["payload"], e["kind"], e["turn_id"]
        check(kind in KINDS and isinstance(p, dict), "invalid event kind/payload")
        check_public(p)
        check(number(e["start_ns"], "start_ns") <= number(e["end_ns"], "end_ns"), "reversed interval")
        after = e["after"]
        check(isinstance(after, list) and len(set(after)) == len(after) and
              set(self.dependencies(e)) <= set(after) <= self.events, "missing, duplicate or cyclic dependency")
        b = self.branches[group, name]
        phase = b.phase
        if turn is not None:
            number(turn, "turn_id")
        if "command" in p:
            check(isinstance(p["command"], str) and "\x00" not in p["command"]
                  and type(p.get("timeout", 180)) in (int, float) and 0 < p.get("timeout", 180) <= 14400,
                  "invalid command or timeout")
        if kind in ("MODEL_WAIT", "TOOL", "TURN_END"):
            check(turn == b.turn + int(kind == "MODEL_WAIT"), "wrong turn boundary")
        elif turn is not None and kind != "FORK":
            check(turn == b.turn, "cross-turn event")
        if kind in ("SNAPSHOT", "FORK", "RELEASE"):
            key = group, identifier(p.get("checkpoint_id"), "checkpoint_id")
        if kind == "ARRIVE":
            check(phase == "new", "duplicate arrival")
            number(p.get("arrival_ns"), "arrival_ns")
            b.phase = "arrived"
        elif kind == "START":
            check(phase == "arrived", "cold start without arrival")
            b.phase = "ready"
            self.live += 1
        elif kind == "FORK":
            snap = self.snapshots[key]
            check(turn in (None, snap.turn), "invalid fork turn")
            if self.strategy == "oracle-tvcache":
                check(phase == "prefix" and b.turn == snap.turn and b.prefix_owner == snap.owner,
                      "fork missing shared prefix waits")
            else:
                check(phase == "new", "illegal child")
            check(self.strategy != "cold-grpo" and snap.purpose == "rollout",
                  "illegal child or non-rollout snapshot")
            check((p.get("parent_branch_id"), p.get("parent_turn_id"), p.get("history_id")) ==
                  (snap.owner, snap.turn, snap.history), "fork context differs from captured turn")
            b.turn, b.tools, b.history = snap.turn, snap.tools, snap.history
            b.phase = "ready"
            snap.users.add(name)
            self.live += 1
        elif kind == "MODEL_WAIT":
            if "imported_wait_ns" in p:
                check(self.imported and p.get("source") == "fixed_reply" and not p.get("attempts"), "unexpected imported wait")
                number(p["imported_wait_ns"], "imported_wait_ns")
            wait_components(p)
            request = identifier(p.get("request_id"), "request_id")
            check((group, request) not in self.requests, "duplicate model request")
            self.requests.add((group, request))
            calls = p.get("call_ids")
            check(isinstance(calls, list) and all(isinstance(c, str) and c for c in calls)
                  and len(set(calls)) == len(calls), "invalid call_ids")
            if "oracle_prefix_wait" in p:
                # A shared VM supplies this path's feedback. The path still
                # waits for its own model decisions before materializing.
                owner = identifier(p.get("prefix_owner"), "prefix_owner")
                shared = self.branches.get((group, owner))
                check(self.strategy == "oracle-tvcache" and p["oracle_prefix_wait"] is True
                      and phase in ("arrived", "prefix") and calls and shared
                      and shared.phase in ("ready", "boundary") and shared.turn + 1 == turn
                      and shared.last in after, "invalid shared prefix wait")
                b.phase, b.turn, b.prefix_owner = "prefix", turn, owner
            else:
                check(phase in ("ready", "boundary"), "decision outside committed boundary")
                b.pending, b.returned, b.phase, b.turn = list(calls), [], "reply", turn
        elif kind == "TOOL":
            check(phase == "reply" and b.pending and b.pending[0] == p.get("call_id"), "tool ID/order mismatch")
            check(isinstance(p.get("command"), str) and "\x00" not in p["command"], "invalid command bytes")
            expected = p.get("expected")
            check(isinstance(expected, dict) and type(expected.get("exit_code")) is int and
                  all(k in expected for k in ("signal", "stdout_visible", "stderr_visible",
                                               "stdout_bytes", "stderr_bytes")), "missing feedback evidence")
            if "normalized_fields" in p or "semantic_feedback_id" in p:
                fields = p.get("normalized_fields")
                check(self.feedback_policy == "shell-v1" and isinstance(fields, list) and fields
                      and all(isinstance(k, str) and k in FIELDS for k in fields)
                      and fields == sorted(set(fields)) and all(
                          isinstance(p.get(key), str) and re.fullmatch("[a-f0-9]{64}", p[key])
                          for key in ("semantic_feedback_id", "feedback_id")),
                      "invalid or undeclared feedback normalization")
            b.returned.append(b.pending.pop(0))
            b.tools += 1
        elif kind == "TURN_END":
            check(phase == "reply" and p.get("call_ids") == b.returned and
                  type(p.get("continuable")) is bool, "unreturned or missing tool result")
            check(not b.pending or p.get("truncated") is True, "incomplete turn")
            b.history = identifier(p.get("history_id"), "history_id")
            if p["continuable"]:
                check(b.returned and not p.get("truncated") and self.within_path_limits(b, next_turn=True),
                      "terminal or exhausted turn cannot continue")
            b.phase = "boundary" if p["continuable"] else "done"
        elif kind == "SNAPSHOT":
            purpose = p.get("purpose")
            if self.strategy == "bpo":
                check(turn == self.branch_turn and p.get("trigger") == "decision_boundary",
                      "BPO snapshot differs from declared decision boundary")
            check(self.strategy != "cold-grpo" or purpose != "rollout", "cold group cannot branch")
            check(phase == "boundary" and p.get("history_id") == b.history and
                  purpose in ("rollout", "recovery", "diagnostic"), "snapshot outside committed boundary")
            check(key not in self.used, "reused checkpoint_id")
            self.used.add(key)
            b.checkpoints.add(key)
            self.snapshots[key] = Snapshot(name, b.turn, b.history, b.tools, eid, purpose)
        elif kind == "RELEASE":
            check(self.snapshots[key].owner == name, "release by non-owner")
            del self.snapshots[key]
        elif kind == "TERMINAL":
            check(phase in ("done", "boundary"), "terminal without committed turn")
            check(type(p.get("sample", True)) is bool, "invalid terminal sample flag")
            identifier(p.get("terminal_reason"), "terminal_reason")
            b.phase = "terminal"
            self.terminal += 1
        elif kind == "VERIFY":
            check(phase == "terminal" and not b.verified and "task_reward" in p, "invalid verification")
            reward = p["task_reward"]
            check(reward is None or (type(reward) is int and reward in (0, 1)), "invalid task reward")
            identifier(p.get("command"), "verifier")
            b.verified = True
        elif kind == "RETIRE":
            check(phase in ("terminal", "pruned") or (phase == "boundary" and b.checkpoints),
                  "retiring incomplete branch")
            b.phase = "retired"
            self.live -= 1
        elif kind == "PRUNE":
            check(phase in ("boundary", "done"), "prune outside complete turn")
            b.phase = "pruned"
        elif kind in ("SCORE", "SELECT"):
            initial = kind == "SCORE" and phase == "ready"
            check((initial or phase in ("boundary", "done", "terminal", "retired")) and p,
                  "invalid search decision")
            if kind == "SCORE":
                check("score" in p and (phase != "retired" or "command" not in p), "missing or late score")
        check(self.live <= self.limits["max_live_vms"] and len(self.snapshots) <= self.limits["max_snapshots"]
              and self.within_path_limits(b), "budget exceeded")
        b.last = eid
        self.events.add(eid)

    def finish(self):
        check(self.events and not self.snapshots and not self.live and
              all(b.phase == "retired" for b in self.branches.values()), "unclosed trace or dependencies")


class Recorder:
    def __init__(self, metadata):
        self.metadata = dict(metadata)
        self.state = TraceState(metadata)
        self.events = []
        self.origin = time.monotonic_ns()
        self.sealed = False

    def now(self):
        return time.monotonic_ns() - self.origin

    def emit(self, kind, branch_id, payload, *, group_id="g0", turn_id=None,
             start_ns=None, end_ns=None, after=()):
        check(not self.sealed, "campaign already sealed")
        seq = len(self.events)
        end = self.now() if end_ns is None else end_ns
        e = dict(event_id=f"e{seq}", seq=seq, group_id=group_id, branch_id=branch_id, kind=kind,
                 turn_id=turn_id, start_ns=end if start_ns is None else start_ns,
                 end_ns=end, payload=payload)
        e["after"] = list(dict.fromkeys([*self.state.dependencies(e), *after]))
        self.state.consume(e)
        self.events.append(e)
        return e

    def seal(self, directory):
        check(not self.sealed, "campaign already sealed")
        self.state.finish()
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        data = b"".join(canonical(e) + b"\n" for e in self.events)
        manifest = dict(self.metadata, trace_version=2, sealed=True, event_count=len(self.events),
                        events_file="events.jsonl", events_sha256=sha256(data).hexdigest())
        # Publish the manifest last. Partial writes never become a replayable campaign.
        with (directory / "events.jsonl").open("xb") as f:
            f.write(data)
        path = directory / "campaign.json"
        with path.open("xb") as f:
            f.write(canonical(manifest) + b"\n")
        self.sealed = True
        return path


def load_campaign(path):
    path = Path(path)
    meta = json.loads(path.read_bytes())
    check(isinstance(meta, dict), "invalid campaign")
    check(meta.get("trace_version") == 2 and meta.get("sealed") is True
          and meta.get("events_file") == "events.jsonl", "require sealed v2 campaign")
    state = TraceState(meta)
    data = (path.parent / "events.jsonl").read_bytes()
    check(sha256(data).hexdigest() == meta.get("events_sha256"), "frozen events changed")
    rows = [json.loads(line) for line in data.splitlines()]
    check(len(rows) == meta.get("event_count"), "missing events")
    for row in rows:
        check(isinstance(row, dict), "invalid event")
        try:
            state.consume(row)
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            raise ValueError(f"invalid event {row.get('event_id')}: {exc}") from exc
    state.finish()
    return meta, rows
