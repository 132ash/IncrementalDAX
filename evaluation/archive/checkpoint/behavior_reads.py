"""Read-after-snapshot evidence for exactly aligned opt17 command windows."""

from bisect import bisect_left
from collections import Counter, defaultdict
import csv
from dataclasses import dataclass
from gzip import GzipFile
from io import TextIOWrapper

from evaluation.checkpoint.probes.stream import PAGE, RECORD
from evaluation.workloads.runner.events import check


def intersection(spans, first, end):
    """Byte overlap with the producer's surviving write union, including gaps."""
    i = bisect_left(spans, (first,))
    if i and spans[i-1][1] > first:
        i -= 1
    count = 0
    while i < len(spans) and spans[i][0] < end:
        left, right = spans[i]
        count += min(end, right) - max(first, left)
        i += 1
    return count


@dataclass(slots=True, frozen=True)
class Version:
    origin: str
    file_id: int
    writer: str
    category: str
    spans: list


@dataclass(slots=True)
class Observation:
    version: Version
    first_read: str = ""
    first_fault: str = ""
    changed: str = ""
    change_kind: str = ""
    post_change: bool = False
    overlap: bool = False
    direct: bool = False


def snapshot(name, files, observations):
    """Keep unmodified ancestors. Overwrite page versions only on the actual path."""
    view = {}
    for key, old in observations.items():
        pages = {i: obs.version for i, obs in old.items() if not obs.changed}
        if pages:
            view[key] = pages
    for ordinal, key in enumerate(sorted(k for k, f in files.items() if f.touched), start=1):
        f = files[key]
        pages = view.setdefault(key, {})
        for first, end in f.touched:
            for i in range(first, end):
                check(i in f.writer and i not in pages, "unresolved RAM-independent file version")
                if f.size and i == f.size // PAGE:
                    category = "tail"
                elif intersection(f.spans, i * PAGE, (i + 1) * PAGE) == PAGE:
                    category = "full"
                else:
                    category = "partial"
                pages[i] = Version(name, ordinal, f.writer[i], category, f.spans)
    return view


def _observe(observations, raw, event, tool_ids, visits):
    """Only an R with a positive result measures bytes. F counts a successful fault."""
    eid = event["event_id"]
    inherited = Counter()
    for off, size, ino, gen, extra, tag in RECORD.iter_unpack(raw):
        if chr(tag) not in "RFWXNTHPA":
            continue
        pages = observations.get((ino, gen))
        if not pages:
            continue
        kind = chr(tag)
        if kind in ("N", "X", "H", "T"):
            # Replacement, inode release, or an unsized fallocate invalidates
            # the whole version. After truncate only complete prefix pages survive.
            indices = (i for i in pages if kind != "T" or (i + 1) * PAGE > off)
        elif kind in ("F", "P"):
            indices = (off,)
        elif kind == "A":
            if extra & 10 != 10:
                continue
            indices = range(off, off + (size + PAGE - 1) // PAGE)
        else:
            check(0 < size and off + size < 1 << 60, "invalid file access")
            indices = range(off // PAGE, (off + size + PAGE - 1) // PAGE)

        for i in indices:
            obs = pages.get(i)
            if obs is None:
                continue
            if obs.changed:
                obs.post_change |= kind == "R"
                continue
            if kind not in ("R", "F"):
                obs.change_kind, obs.changed = kind, eid
                continue
            version = obs.version
            if version.writer in tool_ids and not (kind == "R" and extra):
                inherited[kind] += 1
            stats = visits[version.origin]
            if kind == "F":
                obs.first_fault = obs.first_fault or eid
                stats["fault_visits"] += 1
            else:
                begin, stop = max(i * PAGE, off), min((i + 1) * PAGE, off + size)
                n = intersection(version.spans, begin, stop)
                obs.first_read = obs.first_read or eid
                obs.overlap |= bool(n)
                obs.direct |= bool(extra)
                stats["read_visits"] += 1
                stats["read_bytes"] += stop - begin
                stats["overlap_bytes"] += n
    if event["kind"] == "TOOL":
        check(all(inherited[k] == event["pages"].get("inherited_" + k, 0) for k in ("R", "F")),
              "inherited tool-page visits differ from opt17")


def rereads(view, raw, aligned, tool_ids, edge, tables):
    """Observe one independent child without changing a sibling's starting view."""
    if not all(c["cursor_choices"] == 1 for _, c, _ in aligned):
        tables["rereads"].append(dict(edge, aligned=False))
        return None
    observations = {key: {i: Observation(v) for i, v in pages.items()} for key, pages in view.items()}
    visits = defaultdict(Counter)
    for event, cursor, _ in aligned:
        first = cursor["start_min"] * RECORD.size
        stop = first + cursor["records"] * RECORD.size
        _observe(observations, memoryview(raw)[first:stop], event, tool_ids, visits)

    totals = defaultdict(Counter)
    for pages in observations.values():
        files, read_files = set(), set()
        last = None
        for i, obs in sorted(pages.items()):
            v = obs.version
            origin = v.origin
            files.add(origin)
            if obs.first_read:
                read_files.add(origin)
            counts = totals[origin]
            counts.update(
                parent_pages=1, read_pages=bool(obs.first_read), direct_pages=obs.direct,
                full_reads=bool(obs.first_read) and v.category == "full",
                tail_reads=bool(obs.first_read) and v.category == "tail",
                overlap_pages=obs.overlap, fault_only=bool(obs.first_fault and not obs.first_read),
                first_modified=bool(obs.changed and not obs.first_read and not obs.first_fault),
                no_observation=not (obs.first_read or obs.first_fault or obs.changed),
                modified_after_read=bool(obs.first_read and obs.changed),
                read_after_change=obs.post_change,
            )
            signature = (origin, v.file_id, v.writer, v.category, obs.first_read, obs.first_fault,
                         obs.change_kind, obs.changed, int(obs.overlap), int(obs.post_change))
            if signature == last and tables["ranges"][-1][-1] == i:
                tables["ranges"][-1][-1] += 1
            else:
                tables["ranges"].append([edge["graph"], edge["parent"], edge["branch"],
                                         *signature, i, i + 1])
            last = signature
        for origin in files:
            totals[origin].update(parent_files=1, read_files=int(origin in read_files))
    for origin, counts in sorted(totals.items()):
        check(counts["parent_pages"] == sum(counts[k] for k in
              ("read_pages", "fault_only", "first_modified", "no_observation")), "page outcome mismatch")
        tables["rereads"].append(dict(edge, aligned=True, origin=origin, **counts,
            **{k: visits[origin][k] for k in ("read_visits", "read_bytes", "overlap_bytes", "fault_visits")}))
    return observations


def save_ranges(path, rows):
    """Compress adjacent identical page outcomes, with no guest identifiers or file names."""
    with path.open("wb") as f, GzipFile(filename="", fileobj=f, mode="wb", mtime=0) as gz:
        with TextIOWrapper(gz, encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream, lineterminator="\n")
            writer.writerow(("graph parent branch origin file_id writer category first_read first_fault "
                             "change_kind changed overlap post_change first end").split())
            writer.writerows(rows)
