"""Link branch-local releases and logical reads to the published GPT snapshot pairs."""
import argparse
import csv
from hashlib import sha256
import json
from pathlib import Path
from statistics import mean

from evaluation.workloads.common.sampling.agent_provider import DEFAULT_MODEL
from evaluation.workloads.runner.engine import observable
from evaluation.workloads.runner.events import check, identity
from evaluation.workloads.runner.metrics import M, verify_events
from evaluation.workloads.runner.policy import BRANCH_CAPS, BRANCH_GPT_DIR, EXPLORE_TASKS
from evaluation.workloads.runner.run import check_inputs

RUNS = Path(__file__).resolve().parents[1] / "results/runs.csv"
ROUNDS = ("r1", "r2")


def publication(task, stage, fields):
    """Published payload and the subset consumed by one solve, excluding metadata."""
    check(int(fields[0]) == stage < 4, "wrong release order")
    if task == "hf":
        # FP32 position embeddings, then two attention query matrices per release.
        return int(fields[2]), 4 * 768 * (512 if stage == 0 else 2 * 768)
    # C4 validation stream or Maven small-file stream.
    return int(fields[2]) + int(fields[3]), int(fields[3 if task == "c4" else 2])


def accesses(graph, tools):
    """Follow physical paths once. Each solve reads all ancestral releases once."""
    task = graph["task"]
    measured = task in ("c4", "maven", "hf")
    saved = cross = older = body = selected = reread = 0
    histories = {None: []}
    for wave in graph["waves"]:
        for path in wave["paths"]:
            name, ops = path["id"], path["ops"]
            # A new VM adds one hop to every inherited release.
            history = [(h + 1, n) for h, n in histories[path["parent"]]]
            for index, op in enumerate(ops):
                if task not in EXPLORE_TASKS or op["kind"] != "TOOL":
                    continue
                fields = tools[name, index]
                # Only solves are immediately scored, including repeated attempts.
                if index + 1 < len(ops) and ops[index + 1]["kind"] == "SCORE":
                    if measured:
                        used = int(fields[2]) * 4 if task == "hf" else int(fields[1])
                        check(used == sum(n for _, n in history), "wrong solve payload")
                    for hops, n in history:
                        if hops:
                            cross += 1
                            older += int(hops >= 2)
                            reread += n
                else:
                    size, hot = publication(task, len(history), fields) if measured else (0, 0)
                    history.append((0, hot))
                    if path["save"]:
                        saved += 1
                        body += size
                        selected += hot
            histories[name] = history
    return dict(saved_releases=saved, cross_vm_uses=cross, multihop_uses=older,
                saved_body_mib=body/M if measured else None,
                selected_body_mib=selected/M if measured else None,
                cross_vm_logical_mib=reread/M if measured else None)


def receipt(base, graph, row):
    label, arm = row["graph"], "C" if row["arm"] == "I" else "S"
    folder = base / f"{row['round']}-{label}-{arm}" / "replay" / label / arm
    raw = (folder / "result.json").read_bytes()
    result = json.loads(raw)
    check(sha256(raw).hexdigest() == row["result_sha256"] and result["status"] == "PASS"
          and result["graph_id"] == graph["digest"] == row["digest"] and result["variant"] == arm,
          "wrong GPT receipt")
    verify_events(graph, result)
    with (folder / "feedback.jsonl").open() as stream:
        feedback = {f["event"]: f for f in map(json.loads, stream)}
    events = result["events"]
    tools = {}
    for e in events:
        if e["kind"] == "TOOL":
            f = feedback[e["event_id"]]
            check(f["branch"] == e["branch_id"] and
                  identity(observable(f["actual"], command=f["command"])) == e["feedback_id"],
                  "wrong tool feedback")
            tools[e["branch_id"], e["index"]] = f["actual"]["stdout"].split()
    cuts = [e for e in events if e["kind"] == "SNAPSHOT"]
    pages = sum(e["dax"]["capture"]["installed_pages"] for e in cuts)
    ram = sum(e["ram_layers"][-1]["size"] for e in cuts)/M
    check(len(tools) == int(row["tool_count"]) and len(cuts) == int(row["checkpoint_count"])
          and pages == int(row["installed"]) and (arm == "C" or pages == 0)
          and round(ram, 6) == float(row["ram_mib"]), "GPT summary mismatch")
    values = dict(installed=pages/256, ram=ram)
    if graph["strategy"] == "branch-bpo":
        first, = [e for e in cuts if e["branch_id"] == "cut1"]
        check(first["end_ns"] < min(e["start_ns"] for e in events if e["kind"] == "FORK"),
              "first snapshot overlaps restore")
        values.update(first_installed=first["dax"]["capture"]["installed_pages"]/256,
                      first_ram=first["ram_layers"][-1]["size"]/M)
    return accesses(graph, tools), values


def report(base):
    graphs = check_inputs(BRANCH_GPT_DIR, BRANCH_CAPS, model=DEFAULT_MODEL)
    with RUNS.open() as stream:
        rows = list(csv.DictReader(stream))
    runs = {(r["graph"], r["round"], r["arm"]): r for r in rows}
    check(len(runs) == len(rows) and runs.keys() == {
        (g, rnd, arm) for g in graphs for rnd in ROUNDS for arm in "SI"}, "incomplete GPT pairs")
    for label, graph in graphs.items():
        results = {(rnd, arm): receipt(base, graph, runs[label, rnd, arm])
                   for rnd in ROUNDS for arm in "SI"}
        usage = results["r1", "S"][0]
        check(all(row == usage for row, _ in results.values()), "logical accesses differ")

        def average(arm, key):
            if key.startswith("first_") and graph["strategy"] != "branch-bpo":
                return None
            return mean(results[rnd, arm][1][key] for rnd in ROUNDS)

        yield dict(graph=label, digest=graph["digest"], **usage,
                   installed_mib=average("I", "installed"),
                   S_ram_mib=average("S", "ram"), I_ram_mib=average("I", "ram"),
                   first_installed_mib=average("I", "first_installed"),
                   S_first_ram_mib=average("S", "first_ram"), I_first_ram_mib=average("I", "first_ram"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    rows = list(report(args.base))
    with args.output.open("x", newline="") as stream:
        writer = csv.DictWriter(stream, rows[0].keys(), lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: round(v, 6) if isinstance(v, float) else v for k, v in row.items()})
