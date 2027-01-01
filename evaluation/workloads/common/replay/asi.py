"""One S/I/A comparison. An existing audited S/I pair stays in its original batch."""
import argparse
import json
from pathlib import Path

from evaluation.setup.experiment import readiness
from evaluation.workloads.common.contracts import private_input
from evaluation.workloads.common.graphs import corpus as catalog
from evaluation.workloads.common.graphs.rollout_inventory import approved_inventory
from evaluation.workloads.common.replay import bpo, cost, receipts
from evaluation.workloads.tasks.c4 import space
from evaluation.workloads.runner.backends import BATCHED_REPORT_BUILD
from evaluation.workloads.runner.events import canonical, check
from evaluation.workloads.runner.evidence import BUILDS
from evaluation.workloads.runner.metrics import dump
from evaluation.workloads.runner.policy import ASI_CAPS, UPSTREAM_RETEST_GIB, asi_cap, upstream_only
from evaluation.workloads.runner.run import approved_rollout, read_graph

ORDER = "SIA"


def arm_for(variant):
    return {"A": "A", "S": "S", "I": "C"}[variant]


def folder(base, label, variant):
    return base / f"{label}-r1-{variant}" / "replay" / label / arm_for(variant)


def write(path, record):
    with path.open("xb") as out:
        out.write(canonical(record) + b"\n")


def prior(base, source, record):
    # The absolute path is private. The published record pins the two results.
    path = base / "prior.json"
    if not path.exists():
        return None
    previous = Path(json.loads(path.read_bytes()))
    check(previous.resolve(strict=True) == previous and previous != base
          and (previous / "bpo.json").is_file() and not (previous / "asi.json").exists(),
          "expected a separate original BPO batch")
    original = bpo.locked(previous)
    check(original.read_bytes() == source.read_bytes() and cost.read(previous / "bpo.json") == record,
          "different original graph or reader policy")
    bpo.check_readers(previous, read_graph(original))
    reused = {}
    for variant in "SI":
        cell = folder(previous, source.stem, variant)
        bpo.check_release(cell)
        reused[variant] = cost.read(cell.parents[2] / "runtime-released.json")["result_sha256"]
    record.update(reused=reused)
    return previous


def bind_limited(base, source, record, previous, *, budget=False):
    """Keep the capped repeat and the requested uncapped control separately auditable."""
    check(previous.resolve(strict=True) == previous and previous != base
          and asi_cap(previous, "A") == 12 and "reused" not in record,
          "expected an original ASI comparison")
    original = previous / "frozen" / source.name
    check(original.read_bytes() == source.read_bytes(), "different original BPO")
    cell = folder(previous, source.stem, "A")
    bpo.check_release(cell)
    if budget:
        from evaluation.workloads.tasks.xarray import pipeline
        check((record["task"] in ("maven", "pdf", "cython")
               or record["task"] == "xarrayclean" and record["digest"] == pipeline.REVISED)
              and cost.read(previous / "asi.json")["order"] == ORDER, "unexpected budget control")
    measure = cost.report if budget else cost.limited_upstream
    row, _ = measure(previous, cell.parents[2], source.stem, "A", read_graph(original), "r1", "A")
    check(row["build"] == record["upstream_build"] and row["digest"] == record["digest"],
          "different upstream image or build")
    record.update(order="A", cap_gib=UPSTREAM_RETEST_GIB)
    record["baseline_result" if budget else "limited_result"] = row["result_sha256"]


def group_limit(name):
    # The smaller Python workloads have substantial headroom below 12 GiB.
    # Four simultaneous builds or installations require the larger group limit.
    return 12 if name in ("xarray", "cython") else 32


def followups(base, *, register=None):
    """Bind both remaining graphs to the published BPO before preparing one set of images."""
    lock = base / "asi.json"
    fixed = {} if register else cost.read(lock)
    name = register or fixed["name"]
    task = catalog.task(name)
    check(not upstream_only(base) and not any((base / f).exists() for f in ("prior.json", "bpo.json")),
          "cannot combine follow-up and BPO registrations")
    private_input(base, task)
    original = catalog.origins(name)[1] / "frozen"
    inventory = approved_inventory(base)
    labels = [task + "-rollout-" + policy for policy in ("bpo", "patr", "tvcache")]
    check([p.stem for p in inventory] == labels, "need all three frozen graphs")
    anchor, patr, tv = inventory.values()
    check(all(g["schedule"] == "codex-design-v1" and g["task"] == task
              and g["input"] == anchor["input"] for g in inventory.values())
          and anchor["digest"] == catalog.verify(name)["digest"]
          and all((original / f).read_bytes() == (base / "frozen" / f).read_bytes()
                  for f in (labels[0]+".json", task+".input.json"))
          and all(len(w["paths"]) == 4 for w in patr["waves"])
          and [len(w["paths"]) for w in tv["waves"]] == [1, 1, 1, 4],
          "different BPO, input, or four-way schedule")
    check(patr["registration_digest"] == tv["registration_digest"], "mixed follow-up batches")
    if task == "c4":
        check(anchor["registration_digest"] == patr["registration_digest"] and patr["digest"] == space.GRAPH
              and tv["digest"] == "60d4c54be0e95c6cddd1fcaf16aefad0b6332e1fc11d8e91660f8019e38ed953",
              "unreviewed C4 graphs")
    else:
        check(all(g.get("continued_from") == anchor["digest"] for g in (patr, tv)),
              "different continuation anchor")
    cap = group_limit(name)
    record = dict(name=name, task=task, bpo=anchor["digest"], registration=patr["registration_digest"],
                  graphs={p.stem: g["digest"] for p, g in inventory.items() if p.stem != labels[0]},
                  cap_gib=cap, order=ORDER, wait="zero", clear_cache=False,
                  build=bpo.BUILD_ID, upstream_build=BUILDS["A"])
    if task == "c4":
        record.update(reader=space.READER, root_available_kib=list(space.ROOTS))
    if task == "maven":
        from evaluation.workloads.tasks.maven import stabilize
        record.update(verbose=stabilize.VERBOSE)
    if task == "cython":
        from evaluation.workloads.tasks.cython import display
        record.update(probes=display.load(base, patr)["digest"], reader=display.READER,
                      tree_probes=display.tree_probes()["digest"], inspection=display.INSPECTION)
    if task == "fasttext":
        from evaluation.workloads.tasks.fasttext import log_sizes, training
        check(anchor["digest"] == log_sizes.GRAPH, "different fastText inventory policy")
        record.update(inventory=log_sizes.POLICY, training=training.POLICY)
    if task == "pdf":
        from evaluation.workloads.tasks.pdf import browserslist, display, loopback
        check(loopback.applies(patr) and loopback.applies(tv), "different PDF.js donor")
        check(patr["registration_digest"] == display.REGISTRATION, "different PDF.js build logs")
        if register:
            bpo.register_readers(base, dict(digest=anchor["digest"]))
        bpo.check_readers(base, tv)
        record.update(browserslist=browserslist.registration(fixed.get("browserslist")),
                      empty_hosts_sha256=loopback.DIGEST,
                      build_logs=display.POLICY, inspection=display.INSPECTION)
    if task == "xarrayclean":
        from evaluation.workloads.tasks.xarray import pipeline
        if tv["digest"] == pipeline.TV:
            record["inspection"] = pipeline.TV_POLICY
    if register:
        write(lock, record)
    check(lock.read_bytes() == canonical(record) + b"\n", "different follow-up registration")
    return [p for p in inventory if p.stem in record["graphs"]]


def registered(base, label):
    if label.endswith("-rollout-bpo"):
        return locked(base)
    sources = followups(base)
    source = base / "frozen" / (label + ".json")
    check(source in sources, "unregistered graph")
    return source, None


def locked(base, *, register=None):
    lock = base / "asi.json"
    limited = base / "limited-source.json"
    control = base / "budget-source.json"
    check(sum(p.exists() for p in (base / "prior.json", limited, control)) <= 1, "mixed ASI sources")
    check(not (base / "bpo.json").exists(), "mixed BPO registrations")
    fixed = {} if register else cost.read(lock)
    task = catalog.task(register) if register else fixed["task"]
    private_input(base, task)
    source, graph = bpo.frozen(base, task)
    record = bpo.registration(base, graph)
    current = register is not None or "caps_gib" in fixed
    if current:
        check(not (base / "prior.json").exists() and not upstream_only(base),
              "current comparisons require three independent cells")
        info = catalog.verify("xarray" if task == "xarrayclean" else task)
        check(record["digest"] == info["digest"],
              "different frozen BPO")
        del record["cap_gib"]
        record["caps_gib"] = ASI_CAPS
    if register:
        check(not lock.exists(), "existing ASI registration")
        bpo.register_readers(base, record)
    previous = prior(base, source, record)
    if task == "fasttext":
        from evaluation.workloads.tasks.fasttext import log_sizes
        if record["digest"] == log_sizes.GRAPH:
            record["inventory"] = log_sizes.POLICY
    if task == "xarrayclean":
        from evaluation.workloads.tasks.xarray import pipeline
        if pipeline.applies(record["digest"]):
            record["inspection"] = pipeline.POLICY
    record.update(order=ORDER, upstream_build=BUILDS["A"], clear_cache=False)
    if limited.is_file():
        bind_limited(base, source, record, Path(cost.read(limited)))
    if control.is_file():
        bind_limited(base, source, record, Path(cost.read(control)), budget=True)
    if task == "pdf" and (current or control.is_file() and "browserslist" in fixed):
        from evaluation.workloads.tasks.pdf import browserslist, loopback
        check(record["digest"] == loopback.GRAPH, "unexpected PDF budget graph")
        record["browserslist"] = browserslist.registration(fixed.get("browserslist"))
    if register:
        write(lock, record)
    check(lock.read_bytes() == canonical(record) + b"\n", "different ASI registration")
    bpo.check_readers(base, graph)
    return source, previous


def authorize(args, graph):
    base = args.target.parent.parent
    if graph.get("strategy") in ("rollout-patr", "rollout-tvcache"):
        source, previous = registered(base, args.replay.stem)
        if graph["strategy"] == "rollout-tvcache":
            for earlier in ORDER:
                bpo.check_release(folder(base, graph["task"] + "-rollout-patr", earlier))
    else:
        source, previous = locked(base)
    variant = "I" if args.arm == "C" else args.arm
    out = folder(base, source.stem, variant)
    check(args.replay == source and graph == read_graph(source) and args.out == out
          and args.target == out.parents[2] / "target.json" and not out.exists()
          and (not previous or variant == "A") and args.cap == asi_cap(base, args.arm)
          and not args.clear_cache and not getattr(args, "audit_release", False), "wrong ASI cell or attempted duplicate")
    order = "A" if upstream_only(base) else ORDER
    for earlier in order[:order.index(variant)]:
        bpo.check_release(folder(previous or base, source.stem, earlier))
    readiness.validate_ready(out.parents[2], readiness.asi_manifest(base, args.arm), [(source.stem, args.arm)], 20)


def compare(base, output, *, run=False, pair=False, limited=False, label=None):
    check(not limited or not (run or pair), "limited observations are read-only")
    check(not label or not (pair or limited), "follow-ups require all three systems")
    source, previous = registered(base, label) if label else locked(base)
    followup = label is not None
    retest = upstream_only(base)
    mixed = not retest and asi_cap(base, "A") == ASI_CAPS["A"]
    check(not retest or not (pair or limited), "memory retest requires a single strict A observation")
    graph = read_graph(source)
    approved_rollout(source, graph)
    label = source.stem
    if run:
        receipts.shared_seed(base, asi=True, upstream_only=bool(previous) or retest)
    if output is not None:
        output.mkdir(mode=0o700)
    else:
        check(not run and not limited, "execution requires a report directory")
    status = dict(graph=label, digest=graph["digest"], solo_paths=0, diagnostics="excluded", timing="incomplete")
    rows, cuts, memory = [], [], []
    try:
        for variant in ("A" if retest else "SI" if pair else ORDER):
            arm = arm_for(variant)
            root = previous if previous and variant != "A" else base
            cell = folder(root, label, variant)
            batch = cell.parents[2]
            # Never redispatch a partially started cell or an imported receipt.
            if run and root == base and not batch.exists():
                readiness.execute(base, batch.name, [(label, arm)], caps={label: asi_cap(base, arm)},
                                  quiet_intervals=20, expected_build=BATCHED_REPORT_BUILD,
                                  graph_paths={label: source}, asi=True)
            measure = cost.limited_upstream if limited and variant == "A" else cost.report
            options = {"memory": memory} if output is None or followup else {}
            row, saves = measure(root, batch, label, arm, graph, "r1", variant, **options)
            if retest or mixed or followup:
                row["cap_gib"] = asi_cap(base, arm)
            check(row["source"] == row["digest"] == graph["digest"] and row["peak_live"] == 4
                  and not row["solo"] and row["saves"] == len(saves)
                  and not any(row[k] for k in ("clear_ms", "attempted", "cleared", "skipped", "resident")),
                  "mismatched BPO, width or checkpoint policy")
            if rows:
                fields = ("calls", "ends", "passed", "saves", "first_count")
                check(all(row[k] == rows[0][k] for k in fields)
                      and [s["cut"] for s in saves] == [s["cut"] for s in cuts if s["variant"] == "S"],
                      "changed actions, verdicts or snapshot boundaries")
                if variant == "I":
                    check(all(row[k] == rows[0][k] for k in ("backing", "build")), "unmatched S/I runs")
            rows.append(row)
            cuts.extend(saves)
            receipts.serial(rows)
            if run and root == base and not (batch / "runtime-released.json").exists():
                receipts.release_runtime(cell, row)
            bpo.check_release(cell)
        if limited:
            dump(output / "limited.csv", rows[-1:])
            dump(output / "limited_saves.csv", [r for r in cuts if r["variant"] == "A"])
        else:
            status["timing"] = "pair" if pair else "verified"
    finally:
        if output is not None:
            if followup:
                dump(output / "memory.csv", memory)
            dump(output / "status.csv", [status])
            for name, records in (("cost", rows), ("saves", cuts)):
                dump(output / (name + ".csv"), [r for r in records if not limited or r["variant"] != "A"])
    return graph, rows, cuts, memory


def compare_followups(base, output, *, run=False):
    sources = followups(base)
    output.mkdir(mode=0o700)
    observations = []
    for source in sources:
        _, rows, _, _ = compare(base, output / source.stem, run=run, label=source.stem)
        if observations:
            check([r["backing"] for r in rows] == [r["backing"] for r in observations],
                  "changed image between graphs")
        observations.extend(rows)
        receipts.serial(observations)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("mode", choices=("asi-run", "asi-report", "asi-release"))
    parser.add_argument("output", type=Path, nargs="?")
    args = parser.parse_args()
    if "graphs" in cost.read(args.base / "asi.json"):
        if args.mode == "asi-release":
            followups(args.base)
            receipts.release_asi_seed(args.base)
        else:
            compare_followups(args.base, args.output, run=args.mode == "asi-run")
    elif args.mode == "asi-release":
        _, old = locked(args.base)
        receipts.release_asi_seed(args.base, upstream_only=bool(old) or upstream_only(args.base))
    else:
        if args.mode == "asi-run":
            check(cost.read(args.base / "asi.json").get("caps_gib") == ASI_CAPS, "use asi-prepare first")
        compare(args.base, args.output, run=args.mode == "asi-run")
