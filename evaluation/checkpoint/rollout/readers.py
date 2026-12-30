"""Follow successful TOOL reads of immutable ancestor versions, one VM at a time."""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from hashlib import sha256
import json
import zlib

from evaluation.checkpoint.probes.records import SHARED_WRITE
from evaluation.checkpoint.probes.stream import GIB, PAGE, RECORD
from evaluation.checkpoint.probes.writers import stable_frame
from evaluation.workloads.runner.events import check
from evaluation.checkpoint.rollout.cache import Cache, index, indices, parent, records


def steady_progress(ops, completed, start_ns, end_ns):
    """Check one feedback count over the *entire* cross-VM observation.

    During capture the last command may still be running. Its cursor can be
    unchanged even after it returns, so only a feedback timestamp closes it.
    """
    return (type(completed) is int and 0 <= completed <= len(ops) and 0 <= start_ns <= end_ns
            and (not completed or ops[completed - 1]["feedback_ns"] <= start_ns)
            and (completed == len(ops) or ops[completed].get("feedback_ns", end_ns + 1) > end_ns))


@dataclass
class Cut:
    # Key within a lineage: ext4 inode, generation, page offset. Value: sealed
    # source identity + byte position, cross-run version (never a physical ID).
    live: dict
    cache: Cache
    status: dict
    cursor: int
    marker: str
    bindings: list
    quiet_cleared: set = field(default_factory=set)


def clear_window(meta, raw, enabled):
    """A clear must follow Z, on the task executing the guest checkpoint."""
    tail = memoryview(raw)[(meta["cut"] - meta["start"]) * RECORD.size:]
    owner = end = None
    for i, (_, _, _, _, extra, tag) in enumerate(RECORD.iter_unpack(tail), 1):
        if tag == ord("["):
            check(enabled and owner is None and extra > 0, "unexpected or duplicate clear")
            owner = extra
        elif tag == ord("]"):
            check(owner == extra and not end, "orphan clear end")
            end = i
        elif tag == ord("d"):
            check(owner and not end, "unbracketed cache deletion")
    check(bool(end) == enabled, "missing guest clear")
    return bytes(tail[:(end or 0) * RECORD.size])


def apply_clear(live, cache, marker):
    """Trace matching ordinary PFNs across deletion, before guest RAM export."""
    status = {}
    for off, size, ino, gen, extra, tag in RECORD.iter_unpack(marker):
        kind = chr(tag)
        if kind == "[":
            status = {k: "skipped" if k in cache.resident else
                      "absent" if k in cache.lost else "unknown" for k in live}
        if kind not in "+-Ud":
            continue
        for i in indices("-" if kind == "d" else kind, off, size):
            key, pfn = (ino, gen, i), extra + i - off
            if key not in live:
                continue
            if kind == "d" and status[key] == "skipped" and cache.resident.get(key) == pfn:
                status[key] = "cleared"
            elif key in status:
                status[key] = "reentered" if status[key] == "cleared" and kind == "+" else "unknown"
            cache.event(key, "-" if kind == "d" else kind, pfn)
    return status


def frozen(name, meta, raw, layout, capture, reader, clear):
    """Keep a still-live generation through later saves, never a descendant copy."""
    bindings = capture["bindings"]
    sizes, sources = index(layout["files"], bindings)
    named = {(ino, gen): (path, digest) for ino, gen, path, digest in layout["versions"]}
    check(len(set(named.values())) == len(named) == len(layout["versions"]), "ambiguous artifact")
    new, cache, counts = parent(records(meta, raw, meta["cut"]), sizes, sources)
    live = {k: (src, (name, *named[k[:2]], k[2])) for k, src in new.items() if k[:2] in named}
    counts["unidentified"] = len(new) - len(live)
    counts["new"] = len(live)
    counts["new_files"] = len({k[:2] for k in live})
    cache.resident = {k: p for k, p in cache.resident.items() if k in live}
    cache.lost.intersection_update(live)
    allowed = {tuple(b["identity"]) for b in bindings if b["kind"] == 0 and b["slot"]}
    carried = set()
    for ino, gen, path, runs in layout.get("carried", []):
        for first, n, dev, inode, pos in runs:
            for i in range(n):
                key = ino, gen, first + i
                pair = reader.live.get(key)
                if pair and pair[1][1] == path and pair[0] == (dev, inode, pos + i * PAGE):
                    carried.add(key)
    for key, pair in reader.live.items():
        if key in reader.changed or pair[0][:2] not in allowed or key not in carried:
            continue
        check(key not in live, "duplicate version of an inherited page")
        live[key] = pair
        if key in reader.cache.resident:
            cache.resident[key] = reader.cache.resident[key]
        elif key in reader.cache.lost:
            cache.lost.add(key)
    check(len({x[0] for x in live.values()}) == len(live), "ambiguous sealed source")
    counts["all_versions"] = len(live)
    marker = clear_window(meta, raw, clear)
    status = apply_clear(live, cache, marker)
    counts["clear"] = dict(Counter(status.values()))
    quiet = live.keys() - reader.recent if reader.last_tool is not None else None
    counts["quiet_last_tool"] = len(quiet) if quiet is not None else None
    quiet_cleared = {k for k in quiet or () if status.get(k) == "cleared"}
    counts["quiet_cleared"] = len(quiet_cleared) if quiet is not None and clear else None
    cursor = meta["cut"] + len(marker) // RECORD.size
    end = (cursor - meta["start"]) * RECORD.size
    digest = sha256(raw[end-RECORD.size:end]).hexdigest()
    return Cut(live, cache, status, cursor, digest, bindings, quiet_cleared), counts


def checked_sample(folder, name, digest):
    raw = (folder / name).read_bytes()
    check(sha256(raw).hexdigest() == digest, "changed pagemap")
    return zlib.decompress(raw)


def frames(folder, stem, shot):
    check(len(shot["rounds"]) == 2 and shot["mapped"] == ("source_sha256" in shot),
          "incomplete interleaved sample")
    ram = [checked_sample(folder, f"{stem}.pm{i}.z", digest)
           for i, digest in enumerate(shot["rounds"])]
    check(all(len(data) == 4 * GIB // PAGE * 8 for data in ram), "invalid guest memory shape")
    mapped = {}
    if shot["mapped"]:
        for dev, ino, pos, frame in json.loads(checked_sample(folder, stem + ".sources.z", shot["source_sha256"])):
            key = dev, ino, pos
            check(pos >= 0 and not pos % PAGE and frame > 0 and key not in mapped, "invalid source frame")
            mapped[key] = frame
    return ram, mapped


class Reader:
    """A demand belongs to the incarnation which was read, never to its replacement."""

    def __init__(self, parent_cut, meta, raw, indexed):
        self.live = parent_cut.live if parent_cut else {}
        self.status = parent_cut.status.copy() if parent_cut else {}
        self.quiet_cleared = parent_cut.quiet_cleared if parent_cut else set()
        if parent_cut:
            check(meta["start"] == parent_cut.cursor and meta.get("inherited_marker") == parent_cut.marker,
                  "different inherited end marker")
        self.cache = Cache(parent_cut.cache if parent_cut else None)
        self.by_source = {source: k for k, (source, _) in self.live.items()}
        self.bound = {(b["binding"], b["generation"]): b for b in parent_cut.bindings
                      if b["kind"] == 0} if parent_cut else {}
        self.files = defaultdict(set)
        for key in self.live:
            self.files[key[:2]].add(key[2])
        self.changed, self.active, self.tool = set(), {}, set()
        self.reads, self.writes = defaultdict(set), defaultdict(set)
        self.routes = defaultdict(set)
        self.recent = set()
        self.last_tool = max((op["start"] for op in meta["ops"] if op["kind"] == "TOOL"), default=None)
        self.indexed = indexed
        self.raw, self.meta = memoryview(raw), meta
        self.cursor = meta["start"]
        self.progress = 0
        self.ops = meta["ops"]
        check(not self.ops or self.ops[0]["start"] >= self.cursor, "guest access predates parent clear")

    def demand(self, key, role, route):
        if key in self.changed or not role:
            return
        self.reads[role].add(key)
        if self.last_tool is not None and self.ops[self.progress]["start"] >= self.last_tool:
            self.recent.add(key)
        if role != "TOOL":
            return
        self.tool.add(key)
        self.routes[route].add(key)
        if route == "fault":
            self.active.setdefault(key, ("unknown", self.progress + 1))
            return  # D2 alone cannot prove the successful copy.
        previous = self.active.get(key)
        if previous and previous[0] == route:
            return
        if previous and previous[0] != "unknown":
            route = "ambiguous"
        self.active[key] = (route, self.progress + 1)

    def advance(self, end):
        """Apply every mutation, including events outside application windows."""
        check(self.cursor <= end <= self.meta["end"], "overlapping or invalid sweep")
        start = self.meta["start"]
        data = self.raw[(self.cursor - start) * RECORD.size:(end - start) * RECORD.size]
        invalid = set()
        for pos, (off, size, ino, gen, extra, tag) in enumerate(RECORD.iter_unpack(data), self.cursor):
            kind, file = chr(tag), (ino, gen)
            check(kind in "RFwWPTHXNVALD+-UMbQJKCISZEqjk!=?", "unknown guest event")
            while self.progress < len(self.ops) and pos >= self.ops[self.progress]["end"]:
                self.progress += 1
            op = self.ops[self.progress] if self.progress < len(self.ops) else None
            role = op["kind"] if op and op["start"] <= pos else None
            if kind == "W" and role:
                self.writes[role].update((*file, i) for i in indices(kind, off, size))
            if (self.last_tool is not None and pos >= self.last_tool and kind in "RFW"
                    and not extra and any(self.writes.values())):
                for i in indices(kind, off, size):
                    key = (*file, i)
                    if key in self.writes["TOOL"]:
                        self.recent.add(key)
            if kind == "D" and extra in (1, 2) and role and self.live:
                b = self.bound.get(file)
                check(b and off % PAGE == size % PAGE == 0 and size > 0 and (extra == 1 or size == PAGE)
                      and b["offset"] <= off and off + size <= b["offset"] + b["length"],
                      "unbound DAX access")
                if b["slot"]:
                    check(self.indexed, "unexpected incremental DAX on baseline")
                    for addr in range(off, off + size, PAGE):
                        key = self.by_source.get((*b["identity"], addr - b["offset"]))
                        if key is not None:
                            self.demand(key, role, "mapped" if extra == 1 else "fault")
                continue
            if file not in self.files or kind not in "THXNVLwWPA+-URF":
                continue
            if kind == "A" and extra & SHARED_WRITE != SHARED_WRITE:
                continue
            if kind in "RF" and (not role or kind == "R" and extra):
                continue
            for i in self.files[file] if kind in "THXNVL" else indices(kind, off, size):
                key = (*file, i)
                if key not in self.live or key in self.changed:
                    continue
                if kind in "RF":
                    if key in self.cache.resident:
                        route = self.cache.born.get(key, "inherited")
                        self.demand(key, role, "refill" if route in ("refill", "tool_refill") else route)
                    else:
                        if key not in self.active or role != "TOOL":
                            self.demand(key, role, "unknown")
                        elif self.last_tool is not None and pos >= self.last_tool:
                            self.recent.add(key)
                    continue
                self.active.pop(key, None)
                invalid.add(key)
                if kind in "+-U":
                    if self.status.get(key) == "cleared":
                        if kind != "+" or key not in self.cache.lost or role != "TOOL":
                            self.status[key] = "unconfirmed_refill"
                    elif kind == "-" and self.status.get(key) == "skipped" and role:
                        self.status[key] = "lost_in_child"
                    self.cache.event(key, kind, extra + i - off)
                else:
                    self.changed.add(key)
        self.cursor = end
        return invalid

    def sample(self, shot, ram, mapped):
        completed = shot["progress"]
        check(0 <= completed <= len(self.ops) and (not completed or
              self.ops[completed - 1]["end"] <= shot["start"]), "invalid feedback progress")
        if "window_ns" in shot:
            check(steady_progress(self.ops, completed, *shot["window_ns"]),
                  "feedback progress changed during observation")
        self.advance(shot["start"])
        # Require complete tool feedback, never infer comparable progress
        # inside an in-flight command from elapsed time or byte count.
        observed = {}
        for key, (route, ordinal) in self.active.items():
            source, version = self.live[key]
            frame = None
            if ordinal > completed:
                route = "incomplete"
            elif route == "mapped":
                frame = mapped.get(source)
            elif route in ("refill", "inherited"):
                frame = stable_frame(ram, self.cache.resident[key])
            status = self.status.get(key)
            if status == "cleared" and key in self.quiet_cleared:
                status = "quiet_cleared"
            observed[key] = (version, (frame, route, status))
        invalid = self.advance(shot["end"])
        return {version: entry for k, (version, entry) in observed.items() if k not in invalid}

    def counts(self):
        return dict(demand={k: len(self.reads[k]) for k in ("TOOL", "SCORE", "VERIFY", "ARTIFACT")},
                    writes={k: len(self.writes[k]) for k in ("TOOL", "SCORE", "VERIFY", "ARTIFACT")},
                    paths={k: len(v) for k, v in self.routes.items()}, changed=len(self.changed),
                    clear_status=dict(Counter(self.status[k] for k in self.tool if k in self.status)))
