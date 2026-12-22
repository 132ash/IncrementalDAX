"""Compare archived terminal source edits with the visible fork version, offline."""
import argparse
import ast
from base64 import b64decode
import csv
from hashlib import file_digest, sha256
from importlib import import_module
import json
from pathlib import Path

from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import dump

t = import_module("improvements.post-fork-sharing.scripts.trajectories")
REFERENCE = Path(__file__).resolve().parents[2] / "post-fork-sharing/results/trajectories"
PAGE = t.PAGE


def compare(role, terminal, events, parent):
    """Count output occurrences. Never consider a sibling, earlier root or later edit."""
    aligned = {p for data in parent.values() for p in t.pages(data)}
    seen, shifts = set(), set()
    small = inherited = tails = files = writes = read_once = 0
    nonzero = zero = whole = same = other = shifted = absent = 0
    for name, data in terminal.items():
        if len(data) < PAGE:
            small += len(data)
            continue
        before = parent[name]
        calls = events[role, name]
        changed = [i for i, call in enumerate(calls) if call[0] == "write"]
        if not changed:
            check(data == before, "terminal changed without a write")
            inherited += len(t.pages(data))
            continue
        check(calls[changed[-1]][1] == len(data), "partial last write")
        files += 1
        writes += len(changed)
        tails += len(data) % PAGE
        if len(changed) == 1:
            j = changed[0]
            read_once += any(kind == "read" and size == len(before) and start == calls[j][2]
                             for kind, size, start, _ in calls[:j])
        for i, page in enumerate(t.pages(data)):
            if page == bytes(PAGE):
                zero += 1
                continue
            nonzero += 1
            seen.add(page)
            whole += data == before
            if before[i*PAGE:(i+1)*PAGE] == page:
                same += 1
            elif page in aligned:
                other += 1
            elif (pos := before.find(page)) >= 0:
                shifted += 1
                shifts.add(i*PAGE - pos)
            else:
                absent += 1
    check(nonzero == same + other + shifted + absent and whole <= same, "page counts")
    return dict(role=role, files=files, writes=writes, read_then_one_write=read_once,
                inherited_full=inherited, subpage_bytes=small, tail_bytes=tails,
                zero=zero, nonzero=nonzero, unique=len(seen), whole=whole, same=same,
                other_aligned=other, shifted=shifted, absent=absent,
                shift_bytes=" ".join(map(str, sorted(shifts))))


def check_forks(manifest, replay, actions, events, late):
    """Validate cut chronology as well as the source edits leading to S2."""
    task = manifest["task"]
    for snap, group in zip(replay["snapshots"], replay["restore_groups"], strict=True):
        name = snap["name"]
        if name in ("early", "late"):
            owner, depth = "backbone", 2 if name == "early" else 4
        else:
            owner, depth = name.split("-")
            depth = int(depth)
        path = manifest["rollouts"][owner]
        pre = [a for (r, seg, _), a in actions.items() if r == owner and seg in path[:depth]]
        post = [a for (r, seg, _), a in actions.items() if r == owner and seg in path[depth:]]
        check(group["snapshot"] == name and {a["slot"] for a in pre} == {snap["parent_slot"]}
              and max(a["end_ns"] for a in pre) <= snap["start_ns"] <= snap["end_ns"]
              <= min(a["start_ns"] for a in post), "wrong parent or cut")
        for child in group["children"]:
            branch = [a for (r, _, _), a in actions.items() if r == child["role"]]
            check(snap["end_ns"] <= group["start_ns"] <= group["end_ns"]
                  <= min(a["start_ns"] for a in branch)
                  and {a["slot"] for a in branch} == {child["slot"]}, "restore order")
        if owner != "backbone":
            for target in late:
                check(not any(kind == "write" and end <= snap["start_ns"]
                              for kind, _, _, end in events[owner, target]),
                      "inspect changed a source")
    cut = max(a["end_ns"] for (r, s, _), a in actions.items()
              if r == "backbone" and s == "core_verify")
    for name, (segment, steps) in t.TARGETS[task].items():
        shared = [(size, end) for kind, size, _, end in events["backbone", name]
                  if kind == "write" and end <= cut]
        expected = [actions["backbone", segment, f"{i:03d}"] for i in steps]
        check([end for _, end in shared] == [a["end_ns"] for a in expected]
              and all(a["tool"]["exit_code"] == 0 for a in expected)
              and shared[-1][0] == len(late[name]), "prefix edits")


def sphinx_edit(data, command):
    """Apply the two literal replacements in a late suffix, without executing code."""
    script = b64decode(command.split("'")[3], validate=True).decode()
    body = script.partition("\n")[2].split("\nEOF")[0]
    names, text, count = {}, data.decode(), 0

    def value(expr):
        if isinstance(expr, ast.Name):
            return names[expr.id]
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
            return value(expr.left) + value(expr.right)
        return ast.literal_eval(expr)

    for node in ast.parse(body).body:
        if not isinstance(node, ast.Assign):
            continue
        expr = node.value
        if not isinstance(expr, ast.Call):
            names[node.targets[0].id] = value(expr)
        elif isinstance(expr.func, ast.Attribute) and expr.func.attr == "replace":
            old, new, *limit = map(value, expr.args)
            check(text.count(old) == 1 and limit in ([], [1]), "ambiguous suffix edit")
            text = text.replace(old, new)
            count += 1
    check(count == 2, "incomplete Sphinx suffix")
    return text.encode()


def check_late(task, actions, events, files, late):
    """Independently check reconstructed S2 against inherited or edited final bytes."""
    for role in ("late_1", "late_2", "late_3"):
        for name, data in late.items():
            ends = [end for kind, _, _, end in events[role, name] if kind == "write"]
            if ends:
                end, = ends
                action, = (a for (r, _, _), a in actions.items()
                           if r == role and a["end_ns"] == end)
                edit = sphinx_edit if task == "sphinx-7590" else t.literal_edits
                data = edit(data, action["command"])
            check(data == files[role][name], "suffix readback differs")


def reference(table):
    with (REFERENCE / (table + ".csv")).open() as stream:
        return {(r["task"], r["strategy"], r.get("group")): r for r in csv.DictReader(stream)}


def rows(root):
    receipts, groups = reference("receipts"), reference("groups")
    for task in t.TARGETS:
        raw = (root / "performance/fixtures/rl-rollout" / (task + ".json")).read_bytes()
        manifest = json.loads(raw)
        image = root / "build/sparse-agent-fixtures" / task / "base.ext4"
        with image.open("rb") as stream:
            base_sha = file_digest(stream, "sha256").hexdigest()
        initial, late = t.states(task, manifest, image)
        for strategy in t.STRATEGIES:
            saved = receipts[task, strategy, None]
            check((sha256(raw).hexdigest(), base_sha) ==
                  (saved["fixture_sha256"], saved["base_sha256"]), "changed input")
            folder = (root / "results/performance/20261202-agent-comparison/io" /
                      f"7-{task}-{strategy}-pair-1/agent-replay")
            digest = sha256()
            actions, files = t.load_replay(folder, "idax", manifest, strategy, digest)
            _, controls = t.load_replay(folder, "overlaybd", manifest, strategy, digest)
            events, _ = t.streams(folder, actions, t.TARGETS[task], digest)
            check(controls == files and digest.hexdigest() == saved["receipts_sha256"],
                  "changed leaf bytes or replay")
            replay = json.loads((folder / "agent-replay-1-idax.json").read_bytes())
            check_forks(manifest, replay, actions, events, late)
            if strategy != "grpo":
                check_late(task, actions, events, files, late)
            for group, version in (("early", "S1"), ("late", "S2")):
                if strategy == "grpo":
                    version = "base"
                elif strategy == "tvcache-parallel" and task == "prettier-6604":
                    version += "+inspect"
                parent = late if version.startswith("S2") else initial
                paths = [compare(role, files[role], events, parent)
                         for role in t.ROLES if role.startswith(group)]
                previous = groups[task, strategy, group]
                for key in ("nonzero", "zero", "inherited_full", "tail_bytes", "subpage_bytes"):
                    check(sum(p[key] for p in paths) == int(previous[key]), "coverage " + key)
                for path in paths:
                    yield dict(task=task, strategy=strategy, origin=version, **path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--idaxfs", type=Path, default=Path("idaxfs"))
    args = parser.parse_args()
    if args.output.exists():
        parser.error("output directory already exists")
    results = list(rows(args.idaxfs))
    args.output.mkdir()
    dump(args.output / "rollouts.csv", results)
