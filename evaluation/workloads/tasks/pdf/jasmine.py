"""Check the randomized Jasmine report and the three views of the same test log."""
from collections import Counter
from functools import lru_cache
import json
import re

from evaluation.workloads.runner.events import check, identity

DIGEST = "365f88d97f2b72cf185138a940a5f2098051d638b655394431c98b8b7b6fd84d"
PORT = re.compile(r"Server running at http://127\.0\.0\.1:([1-9]\d{0,4})/$")
SEED = re.compile(r"Randomized with seed (\d{5})")
TAIL = re.compile(r"Randomized with seed (\d{5}) \(jasmine --random=true --seed=\1\)")
TICK = "        at process.processTicksAndRejections (node:internal/process/task_queues:103:5)"
WORKER = "pdfworker_api checks that the *official* PDF.js-worker API exposes the expected functionality"


@lru_cache(maxsize=1)
def references():
    from evaluation.workloads.common.graphs.corpus import execution
    data = json.loads((execution("pdf") / "jasmine.json").read_bytes())
    check(identity(data) == DIGEST, "different PDF.js verification references")
    records = {int(i): value for i, value in data["observations"].items()}
    return records, data["reasons"]


@lru_cache(maxsize=1)
def reports():
    return {identity(item["feedback"]): (i, item["command"]) for i, item in references()[0].items()}


def number(op):
    match = reports().get(op.get("expected"))
    if match and match[1] == identity(op["command"]):
        return match[0]


def names(lines, start=1):
    result = []
    for n, line in enumerate(lines, start):
        prefix = f"{n}) "
        check(line.startswith(prefix) and len(line) > len(prefix), "wrong Jasmine index")
        result.append(line[len(prefix):])
    check(len(result) == len(set(result)), "duplicate Jasmine spec")
    return result


def progress(lines, servers):
    ports = []
    marks = ""
    for line in lines:
        match = PORT.search(line)
        if match:
            ports.append(int(match[1]))
            line = line[:match.start()]
        marks += line
    check(len(ports) == servers and all(0 < p <= 65535 for p in ports), "wrong local server")
    return Counter(marks)


def seed(line, pattern):
    match = pattern.fullmatch(line)
    check(match, "missing Jasmine seed")
    return match[1]


def failures(lines):
    """Keep every message, stack, source coordinate and test name."""
    start = lines.index("Pending:")
    report = "\n".join(lines[88:start])
    chunks = report.split("\n\n")
    check(len(chunks) == 12, "different Jasmine failure count")
    result = {}
    for n, chunk in enumerate(chunks, 1):
        head, _, detail = chunk.partition("\n")
        name, = names([head], n)
        # A rejected worker import can finish on the Node microtask queue.
        if name == WORKER:
            detail = detail.removesuffix("\n" + TICK)
        check(name not in result and detail, "duplicate or empty failure")
        result[name] = detail
    return result


def pending(lines, reasons, start):
    """The first 180 lines can end in the middle of a pending-test entry."""
    for i, line in enumerate(lines):
        index, offset = divmod(i, 4)
        if not offset:
            name, = names([line], start + index)
            check(name in reasons, "unknown pending test")
        else:
            check(line == (reasons[name] if offset == 1 else ""), "changed pending reason")
    names(lines[::4], start)


def excerpt(lines, failed):
    """grep -A12 may end partway through a second assertion block."""
    seen = set()
    while lines:
        title, = names(lines[:1], len(seen)+1)
        check(title in failed and title not in seen, "different failure excerpt")
        seen.add(title)
        lines = lines[1:]
        detail = failed[title].split("\n")
        if title == WORKER and lines[len(detail):len(detail)+1] == [TICK]:
            detail.append(TICK)
        detail.append("")
        check(lines[:len(detail)] == detail[:len(lines)], "changed failure details")
        lines = lines[len(detail):]


def compare(i, a, b, reasons, failed):
    check(len(a) == len(b), "changed Jasmine report length")
    if i in (31, 50):
        start = 285 if i == 31 else 38
        check(seed(a[start], SEED) == seed(a[-2], TAIL), "different Jasmine seeds")
        check(progress(a[start+2:start+4], 1) == progress(b[start+2:start+4], 1), "changed spec statuses")
        a[start] = b[start]
        a[-2] = b[-2]
        a[start+2:start+4] = b[start+2:start+4]
        if i == 31:
            check(sorted(names(a[292:311:4])) == sorted(names(b[292:311:4])), "different targeted tests")
            a[292:311:4] = b[292:311:4]
    elif i in (84, 87):
        first, end = (10, 15) if i == 84 else (1, 57)
        check(sorted(names(a[first:end])) == sorted(names(b[first:end])), "different pending tests")
        a[first:end] = b[first:end]
    elif i == 74:
        check(set(names(a[1:4], 10)) <= failed.keys() and set(names(a[4:60])) == reasons.keys(),
              "different failing or pending tests")
        a[1:60] = b[1:60]
    elif i == 76:
        # Both excerpts are also checked byte-for-byte against T74/T78 when the receipt closes.
        offset = int(a[0].split(":")[0])
        check(offset in (228, 229), "wrong grep offset")
        expected = [f"{offset+4*n}:" for n in range(30)]
        check(all(line.startswith(key) for line, key in zip(a[:30], expected)), "wrong pending offsets")
        group = names([line.split(":", 1)[1] for line in a[:30]], 27)
        check(set(group) <= reasons.keys() and names(a[47:120:4], 38) == group[11:], "different pending tail")
        pending(a[47:121], reasons, 38)
        check(a[31] == "7:Failures:" and all(a[n+32].startswith(f"{n+8}-") for n in range(12)),
              "changed failure listing")
        excerpt([line.partition("-")[2] for line in a[32:44]], failed)
        seed(a[-2], TAIL)
        a[:30] = b[:30]
        a[32:44] = b[32:44]
        a[47:121] = b[47:121]
        a[-2] = b[-2]
    elif i == 78:
        seed(a[81], SEED)
        check(progress(a[83:86], 2) == progress(b[83:86], 2) and failures(a) == failed,
              "changed Jasmine failures or progress")
        pos = a.index("Pending:")
        check(pos in (202, 203) and not a[pos+1], "wrong pending count")
        pending(a[pos+2:261], reasons, 1)
        a[81] = b[81]
        a[83:86] = b[83:86]
        a[88:261] = b[88:261]
    check(a == b, "changed PDF.js output")


def same_log(slices):
    """Recompute the grep and tail projections using the actual order, seed and stack frames."""
    _, reasons = references()
    summary, tail, front = (slices[n].split("\n") for n in (74, 76, 78))
    pos = front.index("Pending:")
    heads = [line for line in front[88:pos] if re.match(r"^\d+\) ", line)]
    check(summary[1:4] == heads[-3:] and summary[60] == tail[122]
          and seed(front[81], SEED) == seed(tail[-2], TAIL), "inconsistent Jasmine summaries")
    pending_list = summary[4:60]
    sequence = [x for line in pending_list for x in (line, reasons[line.split(") ", 1)[1]], "", "")]
    check(front[pos+2:261] == sequence[:259-pos] and tail[45:122] == sequence[-78:-1],
          "inconsistent pending order")
    check(tail[:30] == [f"{pos-78+4*n}:{line}" for n, line in enumerate(pending_list) if n >= 26]
          and tail[32:44] == [f"{i+8}-{line}" for i, line in enumerate(front[88:100])],
          "inconsistent Jasmine failure or grep excerpt")
