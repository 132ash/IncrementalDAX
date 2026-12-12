"""Validate and schedule frozen TVCache decisions from a completed replay."""
from graphlib import CycleError, TopologicalSorter
import json
from pathlib import Path

from ..events import check, identifier

DECISION_FIELDS = ("cache_hit", "cache_bypass", "hit_source", "restore_source", "redo_sources", "captured")
_ALLOWED = {
    "TOOL": {"cache_hit", "cache_bypass", "hit_source", "restore_source", "redo_sources"},
    "TURN_END": {"captured"},
    "VERIFY": {"restore_source", "redo_sources"},
}


def decision_fields(row):
    """Keep the exact decision, including the distinction between absent and false."""
    return {key: row[key] for key in DECISION_FIELDS if key in row}


def _dependencies(event, decisions):
    # A concurrent sibling may finish first despite a larger trace sequence.
    decision = decisions.get(event["event_id"], {})
    sources = [decision[k] for k in ("hit_source", "restore_source") if k in decision]
    return list(dict.fromkeys([*event["after"], *sources]))


def controlled_schedule(events, decisions):
    """Order replay by both causal and cache dependencies without changing the trace."""
    ordered = {e["event_id"]: dict(e, after=_dependencies(e, decisions)) for e in events}
    graph = TopologicalSorter({eid: e["after"] for eid, e in ordered.items()})
    return [ordered[eid] for eid in graph.static_order()]


def _validate_links(events, decisions):
    def source(ref, event, kind):
        check(isinstance(ref, str) and ref in events and events[ref]["kind"] == kind
              and events[ref]["group_id"] == event["group_id"], "expected same-group " + kind + " source")
        return decisions[ref]

    for eid, d in decisions.items():
        event = events[eid]
        if "hit_source" in d:
            ref = d["hit_source"]
            miss = source(ref, event, "TOOL")
            check(miss["cache_hit"] is False and not miss.get("cache_bypass"),
                  "hit_source must refer to an executed cache miss")
        if "restore_source" in d:
            ref = d["restore_source"]
            check(source(ref, event, "TURN_END").get("captured") is True,
                  "restore_source must refer to a captured turn")
        if "redo_sources" in d:
            check(isinstance(d["redo_sources"], list), "redo_sources must be a list")
            for ref in d["redo_sources"]:
                source(ref, event, "TOOL")
    try:
        TopologicalSorter({eid: _dependencies(e, decisions) for eid, e in events.items()}).prepare()
    except CycleError as exc:
        raise ValueError("cyclic cache control dependencies") from exc


def load_control(path, meta, events):
    """Read one successful result.json against the already loaded frozen campaign."""
    receipt = json.loads(Path(path).read_bytes())
    check(isinstance(receipt, dict) and receipt.get("trace_version") == 2
          and receipt.get("mode") == meta["strategy"] == "cold-grpo"
          and isinstance(receipt.get("cache"), dict), "expected a v2 TVCache replay")
    check(receipt.get("cache_control_id") in (None, ""), "cache control requires online decisions")
    check(receipt.get("status") == "PASS" and receipt.get("replay_equivalent") is True
          and receipt.get("infra_status") == "ok" and not receipt.get("cleanup_errors")
          and isinstance(receipt.get("service_cleanup"), dict)
          and receipt["service_cleanup"].get("verified") is True, "unsuccessful replay or unverified cleanup")
    check(receipt.get("events_sha256") == meta["events_sha256"], "cache control events differ")
    expected = sum(e["kind"] == "TERMINAL" and e["payload"].get("sample", True) for e in events)
    check(all(type(receipt.get(k)) is int and receipt[k] == expected
              for k in ("expected_rollouts", "completed_rollouts")), "cache control sample count differs")

    run_id = identifier(receipt.get("run_id"), "run_id")
    frozen = {e["event_id"]: e for e in events}
    rows = receipt.get("events")
    check(isinstance(rows, list) and len(rows) == len(frozen), "missing or extra cache replay events")
    seen, decisions = set(), {}
    for row in rows:
        check(isinstance(row, dict), "invalid cache replay event")
        eid = identifier(row.get("event_id"), "event_id")
        check(eid in frozen and eid not in seen, "unknown or duplicate cache replay event")
        seen.add(eid)
        event = frozen[eid]
        check(row.get("run_id") == run_id and row.get("status") == "PASS"
              and all(k in row and row[k] == event[k] for k in ("kind", "group_id", "branch_id", "turn_id")),
              "failed or mismatched cache replay event " + eid)
        kind, d = event["kind"], decision_fields(row)
        check(d.keys() <= _ALLOWED.get(kind, set()), "unexpected cache decision on " + kind)
        for key in ("cache_hit", "cache_bypass", "captured"):
            check(key not in d or type(d[key]) is bool, "invalid " + key)
        if kind == "TOOL":
            check("cache_hit" in d and d["cache_hit"] == ("hit_source" in d),
                  "missing or inconsistent cache hit decision")
            if d["cache_hit"]:
                check(not d.get("cache_bypass") and not {"restore_source", "redo_sources"} & d.keys(),
                      "cache hit cannot bypass or materialize")
        if d.get("captured"):
            check(event["payload"]["continuable"] is True, "capture at terminal turn")
        if kind in _ALLOWED:
            decisions[eid] = d
    _validate_links(frozen, decisions)
    captures = sum(d.get("captured", False) for d in decisions.values())
    check(receipt["cache"].get("captures", 0) == captures, "incomplete cache capture records")
    return decisions
