#!/usr/bin/env python3
"""Find explicit write → use pairs in committed linear traces. Never run commands."""
from __future__ import annotations

import argparse
import ast
import csv
import io
import posixpath
import re
import shlex
import warnings
from collections import Counter
from itertools import combinations
from pathlib import Path

from common import (PUBLIC_KINDS, REPO, ROOT, action_key, file_sha, inside, read_json,
                    read_jsonl, write_bytes)

OUTPUT = REPO / "docs/evaluation/analysis/trace-opportunities.csv"
FIELDS = ("task_id", "source", "rollout_id", "steps", "commands", "unknown_exit",
          "producer_steps", "paired", "both_zero", "repeated", "non_script",
          "after_2", "half_step", "at_half", "non_script_after_2", "non_script_at_half",
          "non_script_both_zero", "first_producer", "pairs", "max_prefix", "prefix_peers",
          "prefix_producer", "prefix_pair", "prefix_non_script", "prefix_both",
          "prefix_both_with_cp", "prefix_evidence", "model_name")


def literal(cwd, name):
    """Relative paths use the step cwd, or a symbolic base for missing cwd."""
    if not name or not re.fullmatch(r"[\w./+-]+", name) or name.startswith("-"):
        return None
    path = posixpath.normpath(posixpath.join(cwd, name))
    if path.startswith(("/dev/", "/proc/", "/sys/")):
        return None
    return path


def option(args, flag):
    if flag in args and args.index(flag) + 1 < len(args):
        return args[args.index(flag) + 1]


def python_files(code, cwd, writes, reads):
    """Literal path arguments only. This does not evaluate variables or run code."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        name = getattr(node.func, "attr", getattr(node.func, "id", ""))
        arg = node.args[0]
        if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
            continue
        path = literal(cwd, arg.value)
        if name == "open" and len(node.args) >= 2:
            mode = getattr(node.args[1], "value", None)
            if mode in ("w", "wb", "x", "xb"):
                writes[path] = "data"
        elif name in ("to_csv", "to_parquet", "save_model", "save_pretrained"):
            writes[path] = "data"
        elif name in ("read_csv", "read_parquet", "load_model", "from_pretrained",
                      "train_supervised"):
            reads.add(path)


def events(step, *, include_cp=False):
    """Parse only the first logical line and literal Python -c / heredoc bodies."""
    writes, reads, removed = {}, set(), set()
    cwd = step.get("cwd") or "?"
    if step["tool"] == "write_file":
        writes[literal(cwd, step["path"])] = "file"
    cmd = (step.get("command") or "").replace("\\\n", " ").strip()
    head, _, body = cmd.partition("\n")
    lexer = shlex.shlex(head, posix=True, punctuation_chars=";&|<>")
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        tokens = []
    while tokens:
        stop = next((i for i, tok in enumerate(tokens) if tok in ("&&", "||", ";", "|", "&")), len(tokens))
        more = tokens[stop:stop + 1] == ["&&"]
        args, tokens = tokens[:stop], tokens[stop + 1:] if more else []
        while args and (args[0] == "nohup" or re.match(r"^\w+=", args[0])):
            args.pop(0)
        if args[:2] == ["uv", "run"]:
            args = args[2:]
        if not args:
            break
        exe = posixpath.basename(args[0])
        if exe == "cd":
            new_cwd = literal(cwd, args[1]) if len(args) == 2 else None
            if not new_cwd:
                break
            cwd = new_cwd
        elif exe == "rm":
            removed.update(literal(cwd, x) for x in args[1:])
        elif exe in ("ln", "mv") or (exe == "sed" and "-i" in args):
            removed.add(literal(cwd, args[-1]))
            if exe == "mv":
                removed.update(literal(cwd, x) for x in args[1:-1])
        elif ">>" in args:
            removed.add(literal(cwd, option(args, ">>")))
        elif exe in ("cat", "echo", "printf", "head", "tail") and ">" in args:
            kind = "script" if "<<" in args and body.startswith("#!") else "file"
            writes[literal(cwd, option(args, ">"))] = kind
        elif exe == "cp" and len(args) == 3:
            writes[literal(cwd, args[-1])] = "file"
            if include_cp:
                reads.add(literal(cwd, args[1]))
        elif exe in ("wget", "curl"):
            writes[literal(cwd, option(args, "-O" if exe == "wget" else "-o"))] = "data"
        elif exe in ("gcc", "cc", "g++", "clang", "clang++"):
            writes[literal(cwd, option(args, "-o"))] = "binary"
        elif args[:2] == ["cmake", "--build"]:
            writes[literal(cwd, option(args, "--build"))] = "build"
        elif args[:2] == ["npm", "ci"]:
            writes[literal(cwd, "node_modules")] = "dependency"
        elif args[:2] == ["npx", "gulp"]:
            reads.add(literal(cwd, "node_modules"))
        elif exe == "fasttext" and len(args) > 2:
            if args[1] == "supervised":
                reads.add(literal(cwd, option(args, "-input")))
                prefix = option(args, "-output")
                if prefix:
                    writes[literal(cwd, prefix + ".bin")] = "model"
            elif args[1] in ("test", "predict", "predict-prob"):
                reads.add(literal(cwd, args[2]))
        elif exe in ("python", "python3", "bash", "sh", "node") and len(args) > 1:
            reads.add(literal(cwd, args[1]))
            if exe.startswith("python"):
                if args[1] == "-c" and len(args) >= 3:
                    python_files(args[2], cwd, writes, reads)
                elif marker := option(args, "<<"):
                    python_files(body.partition("\n" + marker)[0], cwd, writes, reads)
        elif exe == "vim":
            reads.add(literal(cwd, option(args, "-S")))
        elif "/" in args[0]:
            reads.add(literal(cwd, args[0]))
    writes.pop(None, None)
    for path in writes:
        if path.endswith((".py", ".sh", ".js", ".vim")):
            writes[path] = "script"
    return writes, reads - {None}, removed - {None}


def find_pairs(steps, *, include_cp=False):
    """Each candidate needs a later, separate step before a known replacement."""
    active, pairs, producers = {}, {}, set()
    for index, step in enumerate(steps, 1):
        if step["step_id"] != index:
            raise ValueError("non-contiguous step_id")
        writes, reads, removed = events(step, include_cp=include_cp)
        for path in list(active):
            if path in writes or any(path == p or path.startswith(p + "/") for p in removed):
                del active[path]
        if step.get("expected_exit_code") not in (0, None):
            continue
        for path, (start, kind) in active.items():
            if path in reads or (kind == "build" and any(p.startswith(path + "/") for p in reads)):
                pairs.setdefault((start, kind, path), []).append(index)
        for path, kind in writes.items():
            producers.add(index)
            if path not in removed:
                active[path] = (index, kind)

    return pairs, producers


def analyze(steps, matches=None):
    n = len(steps)
    pairs, producers = find_pairs(steps) if matches is None else matches
    non_script = {key: uses for key, uses in pairs.items() if key[1] != "script"}

    def crosses(k, matches):
        if not 0 < k < n:
            return ""
        return int(any(start <= k < uses[-1] for (start, _, _), uses in matches.items()))

    def zero(i):
        return steps[i - 1].get("expected_exit_code") == 0

    def both_zero(matches):
        return int(any(zero(i) and any(map(zero, uses)) for (i, _, _), uses in matches.items()))

    return dict(steps=n, commands=sum(bool(s.get("command")) for s in steps),
                unknown_exit=sum(s.get("expected_exit_code") is None for s in steps),
                producer_steps=len(producers), paired=int(bool(pairs)),
                both_zero=both_zero(pairs),
                repeated=int(any(len(uses) >= 2 for uses in pairs.values())),
                non_script=int(bool(non_script)),
                after_2=crosses(2, pairs), half_step=n // 2 if n >= 2 else "",
                at_half=crosses(n // 2, pairs),
                non_script_after_2=crosses(2, non_script),
                non_script_at_half=crosses(n // 2, non_script),
                non_script_both_zero=both_zero(non_script),
                first_producer=min(producers, default=""),
                pairs="|".join(f"{i}>{','.join(map(str, uses))}:{kind}:{path}"
                               for (i, kind, path), uses in sorted(pairs.items())))


def comparable_action(step):
    """An unknown step is a barrier, even when both sides look equally empty."""
    tool = step["tool"]
    args = step.get("arguments") or {}
    if tool in ("bash", "terminal_input"):
        cmd = step.get("command") if tool == "bash" else args.get("keystrokes")
        if not cmd or not cmd.strip() or "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT" in cmd:
            return None
    elif tool == "read_file":
        if not (args.get("path") or "").strip():
            return None
    elif tool == "write_file":
        if not (step.get("path") or "").strip() or not step.get("content_sha256"):
            return None
    else:
        return None
    return action_key(step)


def divergence(left, right):
    """Require two observable, different next actions. A path ending is insufficient."""
    for k, (a, b) in enumerate(zip(left, right)):
        if a is None or b is None:
            return 0
        if a != b:
            return k
    return 0


def analyze_group(traces):
    """Compare every pair within exactly one task and source. Keep every fork depth."""
    keys = {rid: [comparable_action(s) for s in steps] for rid, steps in traces.items()}
    peers = {rid: [] for rid in traces}
    for left, right in combinations(traces, 2):
        k = divergence(keys[left], keys[right])
        if k:
            peers[left].append((k, right))
            peers[right].append((k, left))

    matches = {rid: find_pairs(steps) for rid, steps in traces.items()}
    with_cp = {rid: find_pairs(traces[rid], include_cp=True)[0] for rid in traces if peers[rid]}

    def crossing(pairs, k):
        return {key for key, uses in pairs.items() if key[0] <= k < uses[-1]}

    for rid, steps in traces.items():
        record = analyze(steps, matches[rid])
        longest = max((k for k, _ in peers[rid]), default=0)
        paired, shared, shared_cp, evidence = set(), set(), set(), []
        for k, other in sorted(peers[rid]):
            own = crossing(matches[rid][0], k)
            both = own & crossing(matches[other][0], k)
            extended = crossing(with_cp[rid], k) & crossing(with_cp[other], k)
            paired.update(own)
            shared.update(both)
            shared_cp.update(extended)
            for key in sorted(own | extended):
                start, kind, path = key
                mode = "both" if key in both else "both+cp" if key in extended else "one"
                source_pairs = matches[rid][0] if key in own else with_cp[rid]
                use = next(j for j in source_pairs[key] if j > k)
                evidence.append(f"{k}:{other}:{mode}:{start}>{use}:{kind}:{path}")
        record.update(max_prefix=longest,
                      prefix_peers="|".join(f"{k}:{peer}" for k, peer in sorted(peers[rid])),
                      prefix_producer=int(any(i <= longest for i in matches[rid][1])),
                      prefix_pair=int(bool(paired)),
                      prefix_non_script=int(any(kind != "script" for _, kind, _ in paired)),
                      prefix_both=int(bool(shared)), prefix_both_with_cp=int(bool(shared_cp)),
                      prefix_evidence="|".join(evidence))
        yield dict(rollout_id=rid, **record)


def rows(root=ROOT):
    for manifest in sorted((root / "tasks").glob("*/manifest.json")):
        task = manifest.parent
        meta = read_json(manifest)
        groups = {"public": {}, "legacy": {}}
        models = {}
        for entry in read_json(task / "provenance.json")["trajectories"]:
            if entry["source_kind"] in PUBLIC_KINDS:
                source = "public"
            elif entry["source_kind"] == "legacy_moti_deepseek_sample":
                source = "legacy"
            else:
                raise ValueError(f"unexpected source in {task}")
            trace = inside(task, entry["normalized_path"])
            if file_sha(trace) != entry["normalized_sha256"]:
                raise ValueError(f"trace digest mismatch: {trace}")
            groups[source][entry["rollout_id"]] = read_jsonl(trace)
            models[source, entry["rollout_id"]] = entry["model_name"]
        for source, key in (("legacy", "legacy_trajectory_count"), ("public", "real_trajectory_count")):
            traces = groups[source]
            if len(traces) != meta[key]:
                raise ValueError(f"trace count mismatch: {task} {source}")
            for row in analyze_group(traces):
                yield dict(task_id=task.name, source=source,
                           model_name=models[source, row["rollout_id"]], **row)
        for source, traces in groups.items():
            if not traces:
                yield dict(task_id=task.name, source=source)


def render(records):
    stream = io.StringIO()
    writer = csv.DictWriter(stream, fieldnames=FIELDS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(records)
    return stream.getvalue().encode()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    records = list(rows())
    data = render(records)
    if args.check:
        if not args.output.is_file() or args.output.read_bytes() != data:
            raise SystemExit(f"stale or missing: {args.output}")
    else:
        write_bytes(args.output, data)
    for source in ("public", "legacy"):
        part = [r for r in records if r["source"] == source and "rollout_id" in r]
        print(source, len(part), "traces")
        print("  max_prefix", dict(sorted(Counter(r["max_prefix"] for r in part).items())))
        for field in ("paired", "both_zero", "repeated", "non_script", "after_2", "at_half",
                      "non_script_after_2", "non_script_at_half", "non_script_both_zero",
                      "prefix_producer", "prefix_pair", "prefix_non_script", "prefix_both",
                      "prefix_both_with_cp"):
            values = [r[field] for r in part if r[field] != ""]
            print(f"  {field} {sum(values)}/{len(values)}")


if __name__ == "__main__":
    main()
