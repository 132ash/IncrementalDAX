"""Only a quiescent set of completed groups can cross a process boundary."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path

from evaluation.rollout.events import Recorder, canonical, check, identity


@contextmanager
def campaign_lock(directory, resume):
    directory = Path(directory)
    if not resume:
        if directory.exists():
            raise ValueError("existing campaign retained; only a confirmed pause supports --resume")
        directory.mkdir(mode=0o700, parents=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("another collector owns this campaign") from None
        yield
    finally:
        os.close(fd)


def marker(state):
    return canonical(dict(operation="groups_committed", state_id=identity(state))) + b"\n"


def publish_pause(sampler, result):
    """Commit last, after run_case has confirmed service and device cleanup."""
    check(result["status"] == "PAUSED" and result.get("service_cleanup", {}).get("verified") is True
          and not sampler.api.indeterminate and not sampler.live and not sampler.snapshots,
          "cannot checkpoint indeterminate work or unverified cleanup")
    sampler.trace.state.finish()
    state = dict(metadata=sampler.meta, events=sampler.trace.events, completed=sampler.next_group,
                 lanes=sampler.lanes, outcomes=sampler.outcomes, setup_missing=sampler.setup_missing,
                 elapsed_ns=result["elapsed_ns"], segments=sampler.segments, peak=sampler.peak,
                 tokens=sampler.api.tokens, cost=sampler.api.cost, api_peak=sampler.api.peak,
                 fingerprint=sampler.api.fingerprint, journal_position=sampler.journal_position)
    with (sampler.directory / "journal.jsonl").open("ab") as journal:
        check(journal.tell() == sampler.journal_position, "journal changed after draining")
        with (sampler.directory / "resume.json").open("wb") as file:
            file.write(canonical(state))
            file.flush()
            os.fsync(file.fileno())
        journal.write(marker(state))
        journal.flush()
        os.fsync(journal.fileno())


def read_pause(directory, metadata, pause_after=None):
    """Preflight the remaining budget and trace before reading credentials."""
    directory = Path(directory)
    check(not (directory / "frozen").exists(), "campaign already sealed")
    check(not (directory / "PAUSE").exists(), "remove the PAUSE marker before resuming")
    path = directory / "resume.json"
    check(path.is_file(), "no confirmed group boundary; unfinished work is indeterminate")
    state = json.loads(path.read_bytes())
    check(state["metadata"].get("host_id") == metadata.get("host_id") and metadata.get("host_id"),
          "sampling host changed or missing")
    check(state["metadata"] == metadata, "sampling configuration, build, task or mode changed")
    with (directory / "journal.jsonl").open("rb") as journal:
        journal.seek(state["journal_position"])
        expected = marker(state)
        check(journal.read(len(expected) + 1) == expected,
              "changed checkpoint or indeterminate activity since the last group boundary")
        size = journal.tell()
    limits = metadata["budgets"]
    check(0 < state["completed"] < (pause_after or limits["groups"]) <= limits["groups"],
          "pause must include at least one new group")
    wall, tokens, cost = (limits[k] for k in ("wall_seconds", "max_total_tokens", "max_cost_usd"))
    check(state["elapsed_ns"] >= 0 and (wall is None or state["elapsed_ns"] < wall * 10**9)
          and state["tokens"] >= 0 and (tokens is None or state["tokens"] <= tokens)
          and state["cost"] >= 0 and (cost is None or state["cost"] <= cost), "saved campaign exceeds budget")
    trace = Recorder(metadata)
    for event in state["events"]:
        trace.state.consume(event)
        trace.events.append(event)
    trace.state.finish()
    check({g for g, _ in trace.state.branches} == {f"g{i}" for i in range(state["completed"])},
          "incomplete groups in checkpoint")
    state.update(trace=trace, journal_size=size)
    return state
