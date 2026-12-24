"""Join actual tool demands in a sibling wave to stable, non-faulting host PFN samples."""
from collections import defaultdict
from itertools import combinations
import json

from evaluation.checkpoint.lifecycle import resident
from evaluation.checkpoint.ownership import FileEvents
from evaluation.checkpoint.probes.stream import ROWS
from evaluation.workloads.runner.events import canonical, check
from .account import events, PAGE


class Readers(FileEvents):
    def __init__(self, task, module):
        super().__init__(task, "C", False, module=module, rows=2 * ROWS)
        self.paths = {}

    async def start(self, p):
        # Keep the original C settings. Only the trace buffer is diagnostic.
        await self.start_stream(p)
        self.paths[p.name] = p

    def frontier(self, engine, wave):
        siblings = defaultdict(list)
        for path in wave["paths"]:
            if path["parent"]:
                siblings[path["parent"]].append(self.paths[path["id"]])
        for parent, paths in siblings.items():
            if len(paths) < 2:
                continue
            capture = engine.saves[parent]["dax"]["capture"]
            sources = {tuple(s["identity"]) for s in capture["sources"]}
            samples = [{p.name: resident(p, sources) for p in paths} for _ in range(3)]
            stable = {p.name: [[*key, v] for key, v in samples[0][p.name].items()
                               if all(r[p.name].get(key) == v for r in samples[1:])] for p in paths}
            with (engine.out / (parent + ".readers")).open("xb") as out:
                out.write(canonical(stable))
        self.paths.clear()


def groups(folder, result, module):
    """Count pages touched by copies or visible faults. Partial copies may round to a page."""
    cuts = {e["branch_id"]: e["dax"]["capture"] for e in result["events"] if e["kind"] == "SNAPSHOT"}
    for parent, capture in cuts.items():
        paths = {e["branch_id"] for e in result["events"] if e["kind"] == "FORK" and e["parent_branch_id"] == parent}
        if len(paths) < 2:
            continue
        stable = json.loads((folder / (parent + ".readers")).read_bytes())
        check(set(stable) == paths, "reader population")
        pfns = {name: {tuple(r[:3]): r[3] for r in rows} for name, rows in stable.items()}
        sources = {(r["binding"], r["generation"]): r for r in capture["bindings"] if r["kind"] == 0}
        seen = defaultdict(set)
        counts = defaultdict(int)
        for name in paths:
            meta = json.loads((folder / (name + ".json")).read_bytes())
            check(meta["module_sha256"] == module and meta["parent"] == parent, "foreign reader stream")
            window = events(folder, name)
            for op in meta["ops"]:
                if op["kind"] != "TOOL":
                    continue
                for tag, pos, length, binding, generation, kind in window(dict(start=op["start"], stop=op["end"])):
                    if tag == "k":
                        counts[name, "block"] += length
                    if tag != "D":
                        continue
                    if kind not in (1, 2) or pos % PAGE or length % PAGE:
                        counts[name, "other"] += length
                        continue
                    b = sources.get((binding, generation))
                    check(b and b["offset"] <= pos and pos + length <= b["offset"] + b["length"],
                          "stale reader coordinate")
                    seen[name, bool(b["slot"])].update((*b["identity"], off - b["offset"])
                                                      for off in range(pos, pos + length, PAGE))
        for left, right in combinations(sorted(paths), 2):
            for inc in (False, True):
                a, b = seen[left, inc], seen[right, inc]
                both = a & b
                paired = both & pfns[left].keys() & pfns[right].keys()
                check(all(pfns[left][k] == pfns[right][k] > 0 for k in paired), "different PFN")
                yield dict(cut=parent, left=left, right=right, source="incremental" if inc else "base",
                           left_pages=len(a), right_pages=len(b), both=len(both),
                           shared=len(paired) if both else None, unobserved=len(both - paired) if both else None,
                           left_block_B=counts[left, "block"], right_block_B=counts[right, "block"],
                           left_other_B=counts[left, "other"], right_other_B=counts[right, "other"])

