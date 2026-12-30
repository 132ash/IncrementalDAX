"""Reconcile archived seven-trajectory source edits. Never execute recorded commands."""
import argparse
import ast
from base64 import b64decode
from collections import defaultdict
import csv
import gzip
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess

from idaxfs.performance.scripts.agent_io_reconcile import reconcile

from evaluation.workloads.runner.events import check
from evaluation.archive.checkpoint.content_report import PAGE, connected

TARGETS = {
    "prettier-6604": {"src/language-js/needs-parens.js": ("core_verify", (2,))},
    "sphinx-7590": {"sphinx/domains/cpp.py": ("core_verify", (3, 4, 5))},
    "xarray-6992": {"xarray/core/dataset.py": ("core_patch", (3,)),
                    "xarray/tests/test_dataset.py": ("core_verify", (7,))},
}
ROLES = ["backbone"] + [f"{group}_{i}" for group in ("early", "late") for i in (1, 2, 3)]
STRATEGIES = ("grpo", "bpo", "tvcache-parallel")


def pages(data):
    return [data[i:i+PAGE] for i in range(0, len(data)-PAGE+1, PAGE)]


def base_pages(image, candidates):
    """Scan the whole 4 KiB-aligned base, retaining only the candidate intersection."""
    matches, digest = set(), sha256()
    with image.open("rb") as source:
        while chunk := source.read(4 << 20):
            check(len(chunk) % PAGE == 0, "partial image")
            digest.update(chunk)
            matches.update(candidates.intersection(pages(chunk)))
    return matches, digest.hexdigest()


def literal_edits(data, command):
    """Reconstruct S2 from literal replacements in the fixed Python heredocs."""
    script = b64decode(command.split("'")[3], validate=True).decode()
    body = script.partition("\n")[2].split("\nEOF")[0]
    text, names, count = data.decode(), {}, 0
    for node in ast.parse(body).body:
        if not isinstance(node, ast.Assign):
            continue
        expr = node.value
        if isinstance(expr, ast.Constant):
            names[node.targets[0].id] = expr.value
        elif (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute)
              and expr.func.attr == "replace"):
            old, new = (names[arg.id] if isinstance(arg, ast.Name) else ast.literal_eval(arg)
                        for arg in expr.args)
            check(text.count(old) == 1, "ambiguous edit")
            text = text.replace(old, new)
            count += 1
    check(count > 0, "missing literal edit")
    return text.encode()


def states(task, manifest, image):
    initial, late = {}, {}
    segments = {s["name"]: s["actions"] for s in manifest["segments"]}
    for name, (segment, steps) in TARGETS[task].items():
        data = subprocess.check_output(["debugfs", "-R", "cat /testbed/" + name, image],
                                       stderr=subprocess.DEVNULL)
        check(len(data) == manifest["baseline"][name][1], "unexpected base source")
        initial[name] = data
        for number in steps:
            data = literal_edits(data, segments[segment][number-1]["command"])
        late[name] = data
    return initial, late


def load_replay(folder, system, manifest, strategy, digest):
    label = "agent-replay-1-" + system

    def load(filename):
        source = (folder / filename).read_bytes()
        digest.update(sha256(source).digest())
        return json.loads(source)

    replay = load(label + ".json")
    config = replay["configuration"]
    check(replay["task"] == manifest["task"] and replay["strategy"] == strategy and
          replay["system"] == ("native" if system == "idax" else system) and
          (config["vcpus"], config["ram_mib"], config["ksm"]) == (2, 3072, False) and
          config["roles"] == ROLES and len(replay["stopped"]) == 7, "wrong replay")
    cleanup = load(label + "-cleanup.json")
    check(cleanup["runtime_removed"] and not cleanup["errors"], "unclean run")
    expected, restored = {}, {}
    for group, cut in (("early", 2), ("late", 4)):
        roles = [f"{group}_{i}" for i in (1, 2, 3)]
        if strategy == "bpo":
            restored[group] = roles
        elif strategy == "tvcache-parallel":
            if manifest["task"] == "prettier-6604":
                restored[f"backbone-{cut}"] = roles[:1]
                restored[f"{roles[0]}-{cut+1}"] = roles[1:]
            else:
                restored[f"backbone-{cut}"] = roles
    check([s["name"] for s in replay["snapshots"]] == list(restored) and
          {g["snapshot"]: [c["role"] for c in g["children"]]
           for g in replay["restore_groups"]} == restored, "unexpected fork")
    segments = {s["name"]: s["actions"] for s in manifest["segments"]}
    files = {}
    for role in ROLES:
        path = manifest["rollouts"][role]
        start = 0 if role == "backbone" or strategy == "grpo" else 2 if role.startswith("early") else 4
        if (strategy == "tvcache-parallel" and manifest["task"] == "prettier-6604"
                and role.endswith(("_2", "_3"))):
            start += 1
        for segment in path[start:]:
            for step in segments[segment]:
                expected[role, segment, step["step"]] = step
        leaf = replay["leaves"][role]
        check(leaf["artifact"] == f"{label}-{role}-files.json", "unexpected artifact")
        artifact = load(leaf["artifact"])
        files[role] = {k: b64decode(v["bytes"], validate=True) for k, v in artifact.items()}
        check(leaf["verification"] == dict(files=len(artifact),
              verified_bytes=sum(map(len, files[role].values()))), "terminal readback")
    actions = {}
    for a in replay["actions"]:
        key = a["role"], a["segment"], a["step"]
        step = expected.pop(key)
        check(step["command"] == a["command"] and step["expected_exit"] == a["expected_exit"] and
              not a["tool"]["timeout"] and replay["leaves"][a["role"]]["slot"] == a["slot"],
              "action mismatch")
        actions[key] = a
    check(not expected, "missing actions")
    return actions, files


def calls(raw, targets):
    """Only decoded calls on an exact source path. Reject an incomplete write."""
    for line in raw.splitlines():
        if "/testbed/" not in line:
            continue
        match = re.search(r" (\w+)\(\d+<[^>]*?/testbed/([^>]+)>", line)
        if not match or match[2] not in targets:
            continue
        kind, name = match.groups()
        size = re.search(r"\)\s+=\s+(-?\d+)\s+<", line)
        if "write" in kind:
            check(kind == "write" and size is not None, "unresolved source write")
        if kind in {"write", "read"} and size and int(size[1]) > 0:
            yield name, kind, int(size[1])


def streams(folder, actions, targets, digest):
    events, writes = defaultdict(list), {}
    for (role, segment, step), a in actions.items():
        tool = a["tool"]
        check(not (tool["io"]["unclassified_calls"] or tool["io"]["unfinished_calls"]),
              "incomplete trace")
        filename = tool["io_trace_artifact"]
        check(filename == f"agent-replay-1-idax-{role}-{segment}-{step}-io.txt.gz", "trace name")
        io = reconcile(folder / filename, tool["io"])
        check(not io["unclassified_calls"], "unclassified calls")
        writes[role, segment, step] = io["logical_write_bytes"]
        raw = (folder / filename).read_bytes()
        digest.update(sha256(raw).digest())
        for name, kind, size in calls(gzip.decompress(raw).decode(errors="replace"), targets):
            events[role, name].append((kind, size, a["start_ns"], a["end_ns"]))
    return events, writes


def summarize(outputs, old):
    """Each branch supplies (terminal bytes, final write end, later reads with sizes)."""
    live, local, zero, old_count, times, branches = 0, 0, 0, 0, {}, []
    for i, records in enumerate(outputs):
        by_file, seen = {}, set()
        for data, end, reads in records:
            chunks = pages(data)
            zero += chunks.count(bytes(PAGE))
            chunks = [p for p in chunks if p != bytes(PAGE)]
            live += len(chunks)
            local += len(chunks) - len(set(chunks) - seen)
            seen.update(chunks)
            by_file[data] = set(chunks) - old
            for page in by_file[data]:
                times[i, page] = end, reads, len(data)
        old_count += len(seen & old)
        branches.append(by_file)
    b = c = d = whole = partial = read_both = read_full = 0
    for page, groups in connected(branches).items():
        count = sum(g.bit_count() for g in groups)
        whole += count - len(groups)
        partial += len(groups) - 1
        if count == 1:
            d += 1
            continue
        for g in groups:
            if g.bit_count() > 1:
                b += g.bit_count()
            else:
                c += 1
        if len(groups) == 2 and count == 2 and not local:
            pair = [times[g.bit_length()-1, page] for g in groups]
            later = max(end for end, _, _ in pair)
            read_both += all(any(start > later for start, _ in reads) for _, reads, _ in pair)
            read_full += all(any(start > later and size == length for start, size in reads)
                             for _, reads, length in pair)
    check(old_count + b + c + d == live - local, "unbalanced pages")
    return dict(nonzero=live, zero=zero, local=local, N=live-local, A=old_count, B=b, C=c, D=d,
                whole=whole, partial=partial, partial_later_reads=read_both if not local else None,
                partial_full_reads=read_full if not local else None)


def group_result(group, strategy, files, events, initial, late, base):
    parent = initial if group == "early" or strategy == "grpo" else late
    old = base.union(*(pages(data) for data in parent.values()))
    outputs, inherited, small, tail = [], 0, 0, 0
    for i in (1, 2, 3):
        role = f"{group}_{i}"
        records = []
        for name, data in files[role].items():
            if len(data) < PAGE:
                small += len(data)
                continue
            check(name in parent, "unaccounted source")
            calls = events[role, name]
            writes = [(size, end) for kind, size, _, end in calls if kind == "write"]
            if not writes:
                check(data == parent[name], "changed without a write")
                inherited += len(data) // PAGE
                continue
            size, end = writes[-1]
            check(size == len(data), "partial final write")
            reads = [(start, n) for kind, n, start, _ in calls if kind == "read"]
            records.append((data, end, reads))
            tail += len(data) % PAGE
        outputs.append(records)
    return dict(group=group, inherited_full=inherited, subpage_bytes=small, tail_bytes=tail,
                **summarize(outputs, old))


def task_tables(root, task):
    fixture = root / "performance/fixtures/rl-rollout" / (task + ".json")
    manifest = json.loads(fixture.read_bytes())
    directory = root / "build/sparse-agent-fixtures" / task
    image = directory / "base.ext4"
    info = json.loads((directory / "fixture.json").read_bytes())
    check(info["image"] == manifest["source_image"] and info["task"] == task and
          info["ext4_bytes"] == image.stat().st_size, "different image")
    receipts, rows, reference = [], [], None
    for strategy in STRATEGIES:
        folder = (root / "results/performance/20261202-agent-comparison/io" /
                  f"7-{task}-{strategy}-pair-1/agent-replay")
        digest = sha256()
        actions, files = load_replay(folder, "idax", manifest, strategy, digest)
        controls, other = load_replay(folder, "overlaybd", manifest, strategy, digest)
        check(files == other and (reference is None or files == reference), "changed leaf bytes")
        if reference is None:
            reference = files
            initial, late = states(task, manifest, image)
            candidates = {page for fs in files.values() for data in fs.values() for page in pages(data)}
            base, image_sha = base_pages(image, candidates)
        events, writes = streams(folder, actions, TARGETS[task], digest)
        cut = max(a["end_ns"] for (r, s, _), a in actions.items()
                  if r == "backbone" and s == "core_verify")
        for name, (segment, steps) in TARGETS[task].items():
            shared = [(size, end) for kind, size, _, end in events["backbone", name]
                      if kind == "write" and end <= cut]
            expected_ends = [actions["backbone", segment, f"{i:03d}"]["end_ns"] for i in steps]
            check([end for _, end in shared] == expected_ends and shared[-1][0] == len(late[name]),
                  "unexpected sequence of source writes before S2")

        for group in ("early", "late"):
            rows.append(dict(task=task, strategy=strategy,
                             **group_result(group, strategy, files, events, initial, late, base)))
        failures = mismatch = changed = total = prefix = 0
        for key, a in actions.items():
            tool, control = a["tool"], controls[key]["tool"]
            check(tool["exit_code"] == control["exit_code"], "paired exit")
            failures += int(tool["exit_code"] != 0)
            mismatch += int(tool["exit_code"] != a["expected_exit"])
            changed += int(any(tool[k] != control[k] for k in ("stdout", "stderr")))
            total += writes[key]
            if key[1] in manifest["rollouts"]["backbone"][:4]:
                prefix += writes[key]
        receipts.append(dict(task=task, strategy=strategy, actions=len(actions), failures=failures,
                             exit_mismatches=mismatch, output_differences=changed, write_bytes=total,
                             prefix_bytes=prefix, fixture_sha256=sha256(fixture.read_bytes()).hexdigest(),
                             base_sha256=image_sha, receipts_sha256=digest.hexdigest()))
    return receipts, rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--idaxfs", type=Path, default=Path("idaxfs"))
    args = parser.parse_args()
    if args.output.exists():
        parser.error("output directory already exists")
    results = [task_tables(args.idaxfs, task) for task in TARGETS]
    args.output.mkdir()
    for filename, groups in zip(("receipts", "groups"), zip(*results), strict=True):
        with (args.output / f"{filename}.csv").open("x", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=groups[0][0], lineterminator="\n")
            writer.writeheader()
            for group in groups:
                writer.writerows(group)


if __name__ == "__main__":
    main()
