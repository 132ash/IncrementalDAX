"""Recompute the published C4 path, fork and system counts without private inputs."""
from collections import Counter, defaultdict
import csv
from hashlib import sha256
from itertools import combinations, takewhile
from math import isclose
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "batches/40N9xYUg/rollout"
BPO, PATR, TV = ("c4-rollout-" + s for s in ("bpo", "patr", "tvcache"))


def check(ok, message):
    if not ok:
        raise ValueError(message)


def sample(tables):
    samples = tables["sampling"]
    check([r["graph"] for r in samples] == [BPO, PATR, TV], "wrong inventory")
    paths, ops = {}, defaultdict(list)
    for row in tables["tools"]:
        ops[row["graph"], row["branch"]].append(row)
    for row in tables["paths"]:
        key = row["graph"], row["branch"]
        own = ops.pop(key, [])
        check(key not in paths and [int(o["tool"]) for o in own] == list(range(1, int(row["tools"])+1))
              and sum(o["status"] != "0" for o in own) == int(row["nonzero"]) and row["timeouts"] == "0",
              "wrong tool inventory")
        parent = row["parent"]
        paths[key] = (paths[row["graph"], parent] if parent else []) + own
    check(not ops, "unpaired tool branch")
    for s in samples:
        graph = s["graph"]
        rows = [r for r in tables["paths"] if r["graph"] == graph]
        check(s["status"] == "frozen" and s["feedback"] == s["dispatched"]
              and sum(int(r["tools"]) + 2 * bool(r["passed"]) for r in rows) == int(s["feedback"])
              and sum(int(r["decisions"]) - int(r["reused"]) for r in rows) == int(s["provider_receipts"])
              and int(s["provider_attempts"]) == int(s["provider_unknown"]) + int(s["provider_receipts"]),
              "changed dispatch or provider counts")
    decisions = {(r["graph"], r["review"]): r for r in tables["decisions"]}
    check(decisions[BPO, "cuts"]["cuts"] == "5 9" and
          [decisions[PATR, f"g{i}-winner"]["winner"] for i in range(4)] == ["g0p0", "g1p0", "g2p0", ""]
          and decisions[TV, "t0"]["depth"] == "2" and decisions[TV, "t1"]["cuts"] == "2 5 9",
          "changed design")

    def keys(path):
        return [(r["command_sha256"], r["feedback_sha256"]) for r in path]

    trunk = paths[BPO, "natural"]
    check(keys(trunk) == keys(paths[BPO, "trunk2"]) and all(
        (r["generation"], r["files"], r["shard_bytes"]) == ("1", "22", "315955910") for r in trunk[4:]),
        "changed trunk or shard observation")
    sources = decisions[TV, "t1"]["sources"].split()
    routes = []
    for i, name in enumerate(sources):
        strategy, branch = name.split("/")
        route = paths[TV if strategy == "extra" else "c4-" + strategy, branch]
        check(all(r["source"] == name for r in paths[TV, f"t{i}"]) and
              [r["command_sha256"] for r in route] == [r["command_sha256"] for r in paths[TV, f"t{i}"]],
              "changed TVCache source")
        routes.append(keys(route))
    depths = Counter(sum(1 for _ in takewhile(lambda p: p[0] == p[1], zip(a, b)))
                     for a, b in combinations(routes, 2))
    check(depths == {2: 3, 5: 2, 9: 1} and [len(r) for r in routes] == [11, 8, 10, 10],
          "changed fork depths")
    return {s["graph"]: s["digest"] for s in samples}


def system(tables, digests):
    status, costs = tables["status"], tables["cost"]
    check([r["graph"] for r in status] == list(digests) and
          [r["timing"] for r in status] == ["verified", "incomplete", "pending"] and
          all(r["diagnostics"] == "excluded" and r["solo_paths"] == "0" for r in status),
          "wrong system denominator")
    diff, = tables["divergence"]
    check(diff["graph"] == PATR and diff["variant"] == "S" and diff["digest"] == digests[PATR]
          and (diff["branch"], diff["tool"], diff["event"]) == ("g0p1", "3", "e14")
          and diff["expected_status"] == diff["actual_status"] == "0" and diff["fields"] == "stdout"
          and diff["expected"] != diff["actual"] and diff["unresolved"] == "e12"
          and int(diff["started"]) == int(diff["replies"]) + 1 == 11 and
          int(diff["used_replay"]) - int(diff["used_a"]) ==
          int(diff["available_a"]) - int(diff["available_replay"]) == 4096, "changed first difference")
    done = [r["graph"] for r in status if r["timing"] == "verified"]
    check([(r["graph"], r["variant"]) for r in costs] == [(g, v) for g in done for v in "SDI"]
          and len({r["result_sha256"] for r in costs}) == len(costs)
          and len({(r["build"], r["backing"]) for r in costs}) == 1, "unpaired system cells")
    for row in status + costs + tables["prefixes"] + tables["effects"]:
        check(row["digest"] == digests[row["graph"]], "different frozen graph")
    saves = defaultdict(list)
    for s in tables["saves"]:
        saves[s["graph"], s["variant"]].append(s)
    finish = 0
    for r in costs:
        g, variant = r["graph"], r["variant"]
        nodes = [p for p in tables["prefixes"] if p["graph"] == g]
        cuts = saves.pop((g, variant))
        check(r["round"] == "r1" and r["solo"] == "0" and r["peak_live"] == "4"
              and not any(int(r[k]) for k in ("cap_hits", "oom", "oom_kill"))
              and finish < int(r["precheck_ns"]) < int(r["finish_ns"]), "invalid timing or resource limit")
        finish = int(r["finish_ns"])
        check(int(r["calls"]) == sum(int(n["tools"]) for n in nodes)
              and int(r["ends"])*2 == sum(int(n["fixed"]) for n in nodes)
              and int(r["passed"]) == int(r["ends"]) == 5
              and int(r["saves"]) == len(cuts)
              and [c["cut"] for c in cuts] == [n["node"] for n in nodes if n["saved"] == "1"],
              "unmatched tools, verdicts or saves")
        for field, total in (("ram_mib", "ram_mib"), ("snapshot_ms", "checkpoint_sum_ms")):
            check(isclose(sum(float(c[field]) for c in cuts), float(r[total]), abs_tol=0.00001),
                  "changed snapshot total")
        check(all(bool(c["attempted"]) == (variant == "D") and (variant == "I" or c["installed"] == "0")
                  for c in cuts), "wrong cache controls")
    check(not saves, "extra saves")
    arms = {(r["graph"], r["variant"]): r for r in costs}
    windows = tables["bpo_windows"]
    check([w["variant"] for w in windows] == list("SDI"), "missing BPO timing windows")
    for w in windows:
        lo, hi = float(w["peak_lo_ms"]), float(w["peak_hi_ms"])
        begin, end = float(w["overlap_start_ms"]), float(w["overlap_end_ms"])
        check(w["result_sha256"] == arms[BPO, w["variant"]]["result_sha256"] and lo <= hi
              and w["first_tools"] == "b0p0 b0p1 b1p1"
              and isclose(end-begin, 1000*float(w["overlap_s"]), abs_tol=0.001)
              and (begin <= lo and hi <= end if w["variant"] == "S" else lo > float(w["last_tool_ms"])),
              "changed BPO peak or tool window")
    effects = tables["effects"]
    check([(r["graph"], r["baseline"]) for r in effects] == [(g, v) for g in done for v in "SD"],
          "missing system comparison")
    for row in effects:
        g, base = row["graph"], row["baseline"]
        for key, value in row.items():
            if not key.endswith("_pct"):
                continue
            b, i = (arms[g, arm].get(key[:-4]) for arm in (base, "I"))
            if not b or not float(b) or not i:
                check(not value, "unexpected effect without observations")
            else:
                check(isclose(float(value), 100*(float(i)/float(b)-1), abs_tol=0.0003), "changed " + key)
        print(g, "I/" + base, "peak", row["peak_gib_pct"], "%, time", row["seconds_pct"], "%")


def checked_tables(folder):
    files = {p.name: p for p in folder.glob("*.csv")}
    expected = {name: key for key, name in (line.split() for line in (folder / "SHA256SUMS").read_text().splitlines())}
    check({name: sha256(p.read_bytes()).hexdigest() for name, p in files.items()} == expected,
          "C4 tables differ from published checksums")
    tables = {}
    for path in files.values():
        with path.open(newline="") as f:
            tables[path.stem] = list(csv.DictReader(f))
    return tables


def memory(reference, diagnostic):
    costs = {r["variant"]: r for r in reference["cost"] if r["graph"] == BPO}
    runs = diagnostic["receipts"]
    check([r["variant"] for r in runs] == list("SDI") and len({r["versions"] for r in runs}) == 1,
          "different shard versions or missing arm")
    for r in runs:
        arm = r["variant"]
        measured = costs[arm]
        check(r["digest"] == measured["digest"] and r["build"] == measured["build"]
              and r["result_sha256"] != measured["result_sha256"] and r["missed"] == "0",
              "mixed diagnostic and cost receipts")
        phases = [p for p in diagnostic["phases"] if p["variant"] == arm]
        check(len(phases) == 11 and all(a["end_s"] == b["begin_s"] for a, b in zip(phases, phases[1:]))
              and phases[0]["begin_s"] == "0.0" and phases[-1]["end_s"] == measured["seconds"]
              and isclose(sum(float(p["gib_s"]) for p in phases), float(measured["gib_s"]), abs_tol=1e-5),
              "phase totals do not match original cost")
        paths = [p for p in diagnostic["paths"] if p["variant"] == arm]
        check({p["branch"] for p in paths} == {"trunk1", "trunk2", "b0p0", "b0p1", "b1p1"}
              and len(paths) == 5 and all(p["splice_bytes"] == "315955910" and p["full_pages"] == "77137"
                                          for p in paths), "missing cp reader or incomplete splice")
        for w in (p for p in diagnostic["windows"] if p["variant"] == arm):
            check(int(w["physical"]) + int(w["shared"]) == int(w["stable_slots"])
                  and int(w["triple"]) <= int(w["multi"]) <= 77137, "inconsistent resident frame totals")
    point, = (r for r in diagnostic["matched"] if r["scope"] == "DI"
              and r["window"] == "first_full_splice" and r["readers"] == "three")
    check(int(point["paired"]) + int(point["unknown"]) == 77137 and
          float(point["I_extra_mib"]) == float(point["D_extra_mib"]) == round(int(point["paired"]) / 128, 6),
          "changed three-reader comparison")
    for row in diagnostic["stock"]:
        files = [f for f in diagnostic["stock_files"]
                 if all(row[k] == f[k] for k in ("scope", "base", "progress"))]
        check(len(files) == int(row["paired"]) and
              round(sum(int(f["base_frames"])-int(f["I_frames"]) for f in files)/256, 6)
              == float(row["G_mib"] or 0), "changed stock sharing evidence")
    print(f"C4 ITKvs5XD, 3 independent diagnostics. D/I paired {point['paired']}/77137, "
          f"ordinary cache difference {point['D_minus_I_mib']} MiB at the first full splice observation.")


def shared_reads(reference, trial):
    old = {r["variant"]: r for r in reference["cost"] if r["graph"] == BPO}
    d, i, new = trial["cost"]
    for v, row in (("D", d), ("I", i)):
        check(old[v].items() <= row.items(), "different historical control")
    check(new["variant"] == "I" and new["round"] == "trial" and new["build"] != i["build"]
          and d["recipe"] == i["recipe"] == new["recipe"] and new["digest"] == i["digest"]
          and new["feedback"] == new["exact"] == "27" and new["peak_live"] == "4"
          and new["calls"] == "17" and new["passed"] == new["ends"] == "5"
          and new["solo"] == new["cap_hits"] == new["oom"] == new["oom_kill"] == "0",
          "incomplete shared reader trial")
    for name, row in (("D", d), ("I", i), ("shared", new)):
        phases = [r for r in trial["phases"] if r["variant"] == name]
        tools = [r for r in trial["tools"] if r["variant"] == name]
        cuts = [r for r in trial["saves"] if (r["variant"], r["round"]) == (row["variant"], row["round"])]
        checks = [r for r in trial["checks"] if r["variant"] == name]
        check(len(phases) == 11 and len(tools) == 17 and len(cuts) == 2 and len(checks) == 5,
              "incomplete C4 breakdown")
        check(isclose(float(row["read_mib"]) * 1024 / int(row["read_ios"]),
                      float(row["read_kib_per_io"]), abs_tol=1e-6), "average read size")
        for items, key, total in ((phases, "gib_s", "gib_s"), (phases, "seconds", "seconds"),
                                  (cuts, "snapshot_ms", "checkpoint_sum_ms"), (cuts, "ram_mib", "ram_mib"),
                                  (tools, "read_mib", "tool_root_read_mib"),
                                  (checks, "read_mib", "verify_root_read_mib")):
            check(isclose(sum(float(r[key]) for r in items), float(row[total]), abs_tol=1e-5),
                  "unbalanced " + total)
        if name != "shared":
            diff = [r for r in trial["delta"] if r["base"] == name]
            check(len(diff) == len(phases) and isclose(
                sum(float(r["mean_effect_gib_s"]) + float(r["duration_effect_gib_s"]) for r in diff),
                float(row["gib_s"]) - float(new["gib_s"]), abs_tol=2e-5), "unbalanced duration effects")
    return new


def terminal(tables, controls, keys, batch):
    live = tables["live"]
    check([r["branch"] for r in live] == ["b0p0", "b0p1", "b1p0", "b1p1", "trunk2"]
          and all(int(r["live_small_pages"]) >= 0 for r in live), "missing live fragment counters")
    checks = {r["branch"]: float(r["elapsed_s"]) for r in tables["checks"] if r["variant"] == "shared"}
    for row in live:
        check(isclose(float(row["end_s"]) - float(row["begin_s"]), checks[row["branch"]], abs_tol=2e-6),
              "verification duration mismatch")
    rows = tables["terminal"]
    check(len(rows) == 2 * len(keys), "missing final verification windows")
    for i, (name, key) in enumerate(keys.items()):
        first, tail = rows[2*i:2*i+2]
        check([first["phase"], tail["phase"]] == ["all_four", "remaining"]
              and first["end_s"] == tail["begin_s"], "overlapping final windows")
        for row in (first, tail):
            seconds = float(row["end_s"]) - float(row["begin_s"])
            check(row["variant"] == name and row["result_sha256"] == controls[key]["result_sha256"]
                  and seconds > 0 and isclose(seconds, float(row["seconds"]), abs_tol=2e-6)
                  and isclose(float(row["gib_s"])*1024, float(row["seconds"])*float(row["avg_mib"]), abs_tol=0.006)
                  and float(row["sampled_max_mib"]) <= float(controls[key]["peak_gib"])*1024 + 0.001,
                  "inconsistent concurrent verification window")
        if key == batch:
            ends = [float(r["end_s"]) for r in live[:-1]]
            check(float(first["begin_s"]) == max(float(r["begin_s"]) for r in live[:-1])
                  and float(first["end_s"]) == min(ends) and float(tail["end_s"]) == max(ends),
                  "incorrect final verification boundary")


def readahead(reference):
    """Require the recorded kernels, common controls and disjoint cold starts."""
    kernels = {
        "SDVhpHJd": "4612e8e282c3f6dad43017933b91b6692ace4c93fb831d318304ea8e36545d6e",
        "n8FhoSpj": "755ebc3ae7865aff599cb193111f9c1593ac26e7d08f41ae92b8215b03f5bfdd",
        "p21vxrkR": "49c45441166c6056d13c82702c6ebd7d1f21c30568e0122f5a708670b40752c5",
        "xYcqxhTg": "6cbe5a60d430a7ee4dadef84c71bbfe34cdbfaaf500983634e6ee3feac2fe3cb",
        "gOuhHhid": "ab4a3c18d1af73d5c5f7ac9cdd217ea568dfe2eccb47bd0db1ab94beac160549",
        "xAnwZB8T": "2b89624aa4ad0d0d1daa249d0c7d983ba8e034d431a95ba9799a7aa4f9f4921c",
        "pHyXVrZU": "a8aef43803b80cfb07cbb440c14a73cc83b9b7415f0829198aaa919e25b120ec",
        "kVXvC4gp": "946901b455de050e98399fcf587c08146027c2a4ce3b2cdca3e46f7345d26930",
    }
    chains = {
        "xYcqxhTg": (["shared", "dax", "native"], "SDVhpHJd", "n8FhoSpj"),
        "gOuhHhid": (["shared", "native", "light"], "SDVhpHJd", "xYcqxhTg"),
        "xAnwZB8T": (["native", "light", "free"], "xYcqxhTg", "gOuhHhid"),
        "pHyXVrZU": (["native", "free", "live"], "xYcqxhTg", "xAnwZB8T"),
        "kVXvC4gp": (["free", "live", "batched"], "xAnwZB8T", "pHyXVrZU"),
    }
    controls, seen = {}, set()
    last = 0
    for batch, build in kernels.items():
        tables = checked_tables(DATA.parents[1] / batch / "rollout")
        row = shared_reads(reference, tables)
        if not controls:
            controls.update({r["variant"]: r for r in tables["cost"][:2]})
            last = int(controls["I"]["finish_ns"])
        check(tables["cost"][:2] == [controls["D"], controls["I"]]
              and row["build"] == build and row["result_sha256"] not in seen
              and last < int(row["precheck_ns"]) < int(row["finish_ns"]),
              "changed trial order, build or C4 comparison")
        seen.add(row["result_sha256"])
        last = int(row["finish_ns"])
        for name, control in controls.items():
            changes = [round(100*(float(row[k])/float(control[k])-1), 2)
                       for k in ("peak_gib", "concurrent_avg_gib", "seconds", "gib_s", "read_ios")]
            print("C4", batch, "vs", name, "peak, concurrent mean, elapsed, memory integral, reads (%)", *changes)
        controls[batch] = row
        if batch in ("pHyXVrZU", "kVXvC4gp"):
            names, earlier, previous = chains[batch]
            keys = dict(zip(names, (earlier, previous, batch), strict=True))
            terminal(tables, controls, dict(D="D", original="I", **keys), batch)
        if batch in ("xAnwZB8T", "pHyXVrZU", "kVXvC4gp"):
            cuts = tables["free"]
            check([c["cut"] for c in cuts] == ["trunk0", "trunk1"], "unexpected free page report")
            inherited = 0
            for cut, saved in zip(cuts, tables["saves"][-2:], strict=True):
                inherited += int(cut["small_pages"])
                check(inherited == int(cut["inherited_pages"]) and int(cut["small_pages"]) >= 0
                      and cut["cut"] == saved["cut"] and 0 <= int(cut["zeroed_bytes"]) <= int(cut["discarded_bytes"])
                      and int(cut["discarded_bytes"]) <= int(cut["dirty_bytes"])
                      and int(cut["dirty_bytes"]) - int(cut["zeroed_bytes"]) <= int(cut["exported_bytes"])
                      and isclose(int(cut["exported_bytes"])/2**20, float(saved["ram_mib"]), abs_tol=1e-6),
                      "unbalanced free page report")
        if batch in chains:
            chain = tables["backing"]
            names, earlier, previous = chains[batch]
            check([x["variant"] for x in chain] == ["original", *names], "missing C4 readahead control")
            for x, key in zip(chain, ("I", earlier, previous, batch), strict=True):
                r = controls[key]
                source = int(x["source_after_t9_pages"])/256
                ram = float(x["ram_at_t9_mib"])
                check(x["result_sha256"] == r["result_sha256"] and ram == float(r["ram_mib"])
                      and float(x["before_forks_s"]) <= float(x["first_fork_s"])
                      and int(x["restore_min_pages"]) <= int(x["restore_max_pages"])
                      and isclose(float(x["before_forks_file_mib"]),
                                  source + ram + float(x["before_forks_other_file_mib"]), abs_tol=2e-6),
                      "unbalanced C4 sealed and RAM backing")


def verify():
    tables = checked_tables(DATA)
    system(tables, sample(tables))
    print(f"C4 40N9xYUg, 3/3 frozen, T2 T5 T9, {len(tables['cost'])}/9 verified. "
          "Stopped at PaTR S g0p1 T3, df used +4096 B. TVCache pending.")
    memory(tables, checked_tables(DATA.parents[1] / "ITKvs5XD/rollout"))
    readahead(tables)


if __name__ == "__main__":
    verify()
