"""Bounded evidence for failed runs. No verdicts, retries, or feedback rewriting."""
import json
import re
from itertools import zip_longest

from .events import identity


def captured_feedback(campaign, events):
    """Index the private journal before timing. Missing or stale text is never evidence."""
    if campaign.parent.name != "frozen":
        return {}
    path = campaign.parent.parent / "journal.jsonl"
    needed = {e["payload"].get("feedback_id") for e in events if e["kind"] == "TOOL"}
    found = {}
    try:
        if path.is_symlink() or not path.is_file():
            return {}
        with path.open("rb") as journal:
            for line in journal:
                if b'"feedback_ready"' not in line:
                    continue
                entry = json.loads(line)
                if not isinstance(entry, dict) or entry.get("operation") != "feedback_ready":
                    continue
                text = entry.get("feedback")
                if isinstance(text, str) and (digest := identity(text)) in needed:
                    found[digest] = text
    except (OSError, ValueError):
        return {}
    return found


# These describe changed spans in already compared lines. No patterns here are
# accepted by the replay policy. Keep unrecognized bytes explicitly separate.
_LINES = [
    re.compile(r"[bcdlps-][rwxstST-]{9}[.+@]? +(?P<links>\d+) +\S+ +\S+ +\d+ +"
               r"(?P<ls_time>[A-Z][a-z]{2} +\d{1,2} +\d\d:\d\d) .+"),
    re.compile(r".*\[\d+/[A-Za-z]{3}/\d{4} (?P<http_time>\d\d:\d\d:\d\d)\] .+"),
    re.compile(r"(?:/proc/|(?:running |started )?pid[ :=]+)(?P<pid>\d+).*", re.I),
    re.compile(r"(?P<integer_line>\d+)"),
    re.compile(r"\d+ (?:passed|failed|skipped).* in (?P<pytest_time>\d+\.\d+)s"),
    re.compile(r"(?P<tcp_slot> *\d+): (?P<local_ip>[0-9A-F]{8}):(?P<local_port>[0-9A-F]{4}) "
               r"(?P<peer>[0-9A-F]{8}:[0-9A-F]{4}) (?P<tcp_state>[0-9A-F]{2}) "
               r"(?P<queues>\S+) (?P<timer>\S+) \S+ +\d+ +\d+ +(?P<inode>\d+) +\d+ +"
               r"(?P<socket>\w+).*"),
]


def changed_fields(left, right):
    if left is None or right is None:
        return ["line_count"]
    if (re.fullmatch(r"coords \{'\w+'(?:, '\w+')+\}", left)
            and re.fullmatch(r"coords \{'\w+'(?:, '\w+')+\}", right)
            and sorted(left[8:-1].split(", ")) == sorted(right[8:-1].split(", "))):
        return ["coords_order"]
    for rule in _LINES:
        a, b = rule.fullmatch(left), rule.fullmatch(right)
        if not (a and b):
            continue
        fields, spans = [], []
        for name in rule.groupindex:
            if a[name] != b[name]:
                fields.append(name)
                spans.append((a.start(name), a.end(name), b[name]))
        for start, end, replacement in reversed(spans):
            left = left[:start] + replacement + left[end:]
        if left != right:
            fields.append("other")
        return fields
    return ["other"]


def feedback_change(expected, actual):
    """Line numbers refer to the complete, bounded model feedback including framing."""
    if expected is None:
        return dict(available=False)
    changed, fields = [], set()
    for n, (a, b) in enumerate(zip_longest(expected.split("\n"), actual.split("\n")), 1):
        if a != b:
            changed.append(n)
            fields.update(changed_fields(a, b))
    return dict(available=True, changed_lines=len(changed), first_lines=changed[:16],
                fields=sorted(fields))


def verifier_summary(result):
    """Summarize observed verifier output without inferring success from text."""
    summary = dict(exit_code=result["exit_code"], timed_out=result.get("timed_out", False))
    for name in ("stdout", "stderr"):
        text = result.get(name, "")
        summary[name + "_bytes"] = result.get(name + "_bytes", len(text.encode()))
        clipped = summary[name + "_truncated"] = result.get(name + "_truncated", False)
        # Never match across the guest's splice between the head and the tail.
        if clipped:
            text = text[len(text) // 2:].partition("\n")[2]
        last = text.rstrip().split("\n")[-1].strip("= ")
        if re.fullmatch(r"\d+ [a-z]+(?:, \d+ [a-z]+)* in \d+(?:\.\d+)?s(?: \(.+\))?", last):
            counts = re.findall(r"(\d{1,9}) (failed|passed|skipped|errors?|xfailed|xpassed)\b", last)
            if counts:
                summary["pytest"] = {key: int(n) for n, key in counts}
        if "error: patch failed:" in text and "patch does not apply" in text:
            summary["patch_conflict"] = True
        if last == "ValueError: missing pyproject.toml":
            summary["missing_pyproject"] = True
    return summary


def exception_details(exc):
    details = dict(error_type=type(exc).__name__)
    for name in ("shell_diagnostics", "rpc_phase"):
        value = getattr(exc, name, None)
        if value is not None:
            details[name] = value
    return details
