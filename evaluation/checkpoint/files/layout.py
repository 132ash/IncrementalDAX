"""Coalesce only pages with verified continuous file, device and source offsets."""

from contextlib import closing
from itertools import islice, zip_longest

from evaluation.checkpoint.probes.sources import PAGE, SourceRoot
from evaluation.workloads.runner.events import check


def spans(root, fi, kind):
    size, extents = root.inode(fi["ino"], fi["gen"])
    check(size == fi["size"] and size % PAGE == 0, "invalid frozen length")
    if kind == "hole":
        check(not extents and fi["blocks"] == 0, "initial hole was allocated")
        return []
    runs, cursor = [], 0
    for first, count, block in extents:
        check(first == cursor, "uninitialized extent or hole")
        for i in range(count):
            sector = 8 * (block + i)
            start = root.sector(sector)
            if start is None:
                check(all(root.sector(sector + n) is None for n in range(1, 8)), "mixed zero")
                slot, pos = -1, 0
            else:
                slot, pos = start
                check(
                    all(root.sector(sector + n) == (slot, pos + 512 * n) for n in range(1, 8)),
                    "split or mixed page",
                )
                check(pos + PAGE <= root.bindings[slot]["length"], "source outside binding")
            if (
                runs
                and runs[-1][3] == slot
                and runs[-1][2] + runs[-1][1] == block + i
                and (slot < 0 or runs[-1][4] + runs[-1][1] * PAGE == pos)
            ):
                runs[-1][1] += 1
            else:
                runs.append([cursor, 1, block + i, slot, pos])
            cursor += 1
    check(cursor * PAGE == size, "incomplete frozen file")
    return runs


def capture(engine, label, names):
    d = engine.probe
    info = engine.saves[label]["dax"]["capture"]
    with closing(SourceRoot(engine.bundle(label), info["bindings"])) as root:
        for name in names:
            if name not in d.identity:
                continue
            fi = d.identity[name]
            kind = d.files[name][0] if label == "base" else "data"
            rows = spans(root, fi, kind)
            d.info[label].setdefault("sources", {})[name] = rows
            d.info[label].setdefault("extents", {})[name] = root.inode(fi["ino"], fi["gen"])[1]
            if kind == "make":
                check(
                    all(slot >= 0 and pos % PAGE == 0 for _, _, _, slot, pos in rows),
                    "nonzero lower lacks aligned source",
                )


def placement(runs):
    """Compare the same page count on compact and dispersed source offsets."""
    windows = {}
    for first, count, _, slot, pos in runs:
        check(slot == 0 and pos % PAGE == 0, "expected aligned base file")
        for i in range(count):
            windows.setdefault((pos + i * PAGE) // (2 << 20), []).append(first + i)
    pairs = [pages[:2] for pages in windows.values() if len(pages) >= 2]
    selected = [page for pair in pairs for page in pair]
    check(len(windows) >= 64 and len(selected) >= 2, "insufficient placement")
    interleaved = (p for column in zip_longest(*windows.values()) for p in column if p is not None)
    return dict(
        compact=list(range(len(selected))),
        dispersed=selected,
        dense=list(range(32768)),
        spread=sorted(islice(interleaved, 32768)),
        scan=list(range(sum(map(len, windows.values())))),
    )
