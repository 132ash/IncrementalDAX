"""Keep archived terminal bytes distinct from observed post-fork rewrites."""
from collections import defaultdict
from importlib import import_module

import pytest

t = import_module("improvements.post-fork-sharing.scripts.trajectories")
P = b"x" * t.PAGE


def test_inherited_late_source_requires_a_write_to_count():
    files = {f"late_{i}": {"source": P + b"1"} for i in (1, 2, 3)}
    events = defaultdict(list)
    events["late_2", "source"] = [("write", len(P)+1, 10, 20)]
    row = t.group_result("late", "bpo", files, events, {}, {"source": P + b"1"}, set())
    assert (row["inherited_full"], row["A"], row["N"], row["whole"]) == (2, 1, 1, 0)
    files["late_3"]["source"] = P + b"2"
    with pytest.raises(ValueError, match="changed without"):
        t.group_result("late", "bpo", files, events, {}, {"source": P + b"1"}, set())


def test_count_participants_and_copies_separately_with_mixed_files():
    x = t.summarize([[(P + tail, 10, [])] for tail in (b"a", b"a", b"b")], set())
    assert (x["N"], x["B"], x["C"], x["whole"], x["partial"]) == (3, 2, 1, 1, 1)
    y = t.summarize([[(P + P, 10, [])], [(P, 20, [])]], {P})
    assert (y["A"], y["local"], y["N"], y["partial"]) == (2, 1, 2, 0)


def test_reader_must_start_after_both_commands_complete():
    left = (P+b"a", 20, [(22, len(P)+1)])
    right = (P+b"b", 25, [(30, len(P)+1)])
    pair = [[left], [right], []]
    assert t.summarize(pair, set())["partial_later_reads"] == 0
    left[2].append((26, 1))
    row = t.summarize(pair, set())
    assert row["partial_later_reads"] == 1 and row["partial_full_reads"] == 0
    left[2].append((27, len(P)+1))
    assert t.summarize(pair, set())["partial_full_reads"] == 1


def test_match_exact_file_and_reject_ambiguous_writes():
    trace = "42 0.0 write(3</testbed/x>, ..., 4096) = 4096 <0.1>"
    assert list(t.calls(trace, {"x"})) == [("x", "write", 4096)]
    assert not list(t.calls(trace, {"a/x"}))
    with pytest.raises(ValueError, match="unresolved"):
        list(t.calls("42 0.0 write(3</testbed/x>, ... <unfinished ...>", {"x"}))


def test_rebuild_literal_substitutions_without_running_commands():
    from base64 import b64encode
    script = b"python - <<'EOF'\nraise RuntimeError()\nold='bad'\ns=s.replace(old, 'good')\nEOF"
    command = "printf '%s' '" + b64encode(script).decode() + "'"
    assert t.literal_edits(b"bad", command) == b"good"
    with pytest.raises(ValueError, match="ambiguous edit"):
        t.literal_edits(b"badbad", command)
