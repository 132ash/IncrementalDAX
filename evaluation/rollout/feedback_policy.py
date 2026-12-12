"""Opt-in presentation differences. Never rewrite the command or the model's input."""
import re

POLICIES = ("strict", "shell-v1")
# Full lines only. Keep sizes, filenames, permissions, test counts and all other
# bytes. In particular, a bare number, an ISO date in data or a duration in an
# assertion is not a presentation field.
_RULES = {
    "ls_mtime": re.compile(
        r"[bcdlps-][rwxstST-]{9}[.+@]? +\d+ +\S+ +\S+ +\d+ +"
        r"((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) +(?:[1-9]|[12]\d|3[01]) "
        r"(?:[01]\d|2[0-3]):[0-5]\d) .+"),
    "service_pid": re.compile(r"(?:started pid[ =:]+|PID )([1-9][0-9]*)(?:: [^\n]+)?", re.I),
    "pytest_elapsed": re.compile(
        r"(?:=+ )?\d+ (?:passed|failed|skipped|errors?|xfailed|xpassed|deselected|warnings?)"
        r"(?:, \d+ (?:passed|failed|skipped|errors?|xfailed|xpassed|deselected|warnings?))*"
        r" in ([0-9]+\.[0-9]+)s(?: =+)?"),
}
FIELDS = frozenset(_RULES)


def presentation(result, bounds):
    """Represent volatile spans as typed boundaries, never as literal placeholders."""
    fields, streams = set(), []
    offset = len(f"exit_code={result['exit_code']}\nstdout:\n".encode())
    for key in ("stdout", "stderr"):
        data = result[key]
        # The guest concatenates equally sized byte slices. A line crossing
        # this join is not an observed line, even if the regex would match.
        join = None
        if result.get(key + "_truncated"):
            if "\ufffd" in data:
                return [], []
            join = offset + len(data.encode()) // 2
        parts, cursor, pos = [], 0, 0
        for line in data.split("\n"):
            end_byte = offset + len(line.encode())
            complete = (not bounds or end_byte < bounds[0] or offset > bounds[1])
            if join is not None and offset <= join <= end_byte:
                complete = False
            offset = end_byte + 1
            for name, pattern in _RULES.items():
                if not complete or (bounds and name != "ls_mtime"):
                    continue
                match = pattern.fullmatch(line)
                if match:
                    start, end = match.span(1)
                    parts.extend((data[cursor:pos + start], [name, end - start if bounds else None]))
                    fields.add(name)
                    cursor = pos + end
                    break
            pos += len(line) + 1
        parts.append(data[cursor:])
        streams.append(parts)
        offset += len("stderr:\n")
    return sorted(fields), streams
