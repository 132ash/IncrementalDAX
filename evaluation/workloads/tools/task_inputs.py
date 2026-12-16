"""Offline v2 task admission and terminal-only verifier materialization."""
import argparse
import base64
import json
from pathlib import Path
import re
import shlex

if __package__:
    from .common import ROOT, file_sha, inside, read_json, sha256
else:
    from common import ROOT, file_sha, inside, read_json, sha256
from evaluation.workloads.contracts import PUBLIC, resolve_uploads


def stage_checks(task_id):
    """Ordered public probes. They affect search policy, never the task or terminal oracle."""
    profile = ROOT.parent / "branching/profiles/stage_checks.json"
    table = read_json(profile).get(task_id, {})
    if not isinstance(table, dict) or any(
            not re.fullmatch("[a-z0-9-]+", name) or not isinstance(command, str)
            or not command.strip() or "\x00" in command for name, command in table.items()):
        raise ValueError("invalid public stage checks")
    return [dict(id=name, command="(\n" + command + "\n)") for name, command in table.items()]


def isolate_checkout(cwd, base):
    """Only for a fresh guest. Images can contain the solution in remote refs or reflogs."""
    if cwd != "/testbed" or not isinstance(base, str) or not re.fullmatch("[0-9a-f]{40}", base):
        raise ValueError("regression task needs a locked /testbed checkout")
    # A local clone can hardlink the *entire* object store even with a shallow
    # ref. Ask upload-pack for just the base tree, then replace Git metadata
    # in the guest. Leave the working files and the package installation alone.
    return f"""set -eu
cd /testbed
test -d .git && test ! -L .git || exit 126
test "$(git rev-parse HEAD)" = {base}
git diff --quiet HEAD --
stage=$(mktemp -d)
git init -q "$stage"
git -C "$stage" fetch -q --no-tags --depth=1 file:///testbed/.git {base}
git -C "$stage" update-ref HEAD {base}
git -C "$stage" read-tree HEAD
mv .git "$stage/original"
mv "$stage/.git" .git
rm -rf -- "$stage"
test "$(git rev-list --all)" = {base}"""


def validate_contract(task):
    m, v, a = (read_json(task / name) for name in ("manifest.json", "validator.json", "assets.lock.json"))
    e = m["execution"]
    if any(doc["task_id"] != task.name for doc in (m, v, a)) or m["image"] != a["image"]:
        raise ValueError("task identity or locked image differs")
    if e["architecture"] != "linux/amd64" or e["network"] != "offline":
        raise ValueError("expected an offline linux/amd64 task")
    prompt = read_json(inside(task, e["prompt_ref"]))
    assets = {row["cache_key"]: row for row in a["assets"]}
    if prompt["instance_id"] != task.name or not prompt["problem_statement"].strip() or \
            sha256(prompt["problem_statement"].encode()) != e["prompt_sha256"] or not any(
                (row["url"], row["sha256"]) == (prompt["source_ref"], prompt["source_sha256"]) for row in assets.values()):
        raise ValueError("task statement has no matching source lock")
    destinations = set()
    for upload in [*e.get("static_inputs", []), *e["uploads"]]:
        dst = upload["destination"]
        if not re.fullmatch(r"/opt/asb-input/[A-Za-z0-9_][A-Za-z0-9_.-]*", dst) or dst in destinations:
            raise ValueError("invalid or duplicate input destination")
        destinations.add(dst)
        if any(assets[upload["cache_key"]][key] != upload[key] for key in ("bytes", "sha256")):
            raise ValueError("unlocked upload or static input")
    rule = v["verification"]
    if rule["version"] != 1 or rule["reward"] != "exit_zero" or rule["timeout"] <= 0:
        raise ValueError("unknown verifier version or reward")
    if rule["kind"] == "script":
        path = inside(task, rule["path"])
        compile(path.read_text(), str(path), "exec")
    elif rule["kind"] == "terminal-tests":
        if not rule["test_files"] or not set(rule["test_files"]) <= assets.keys():
            raise ValueError("missing pinned test files")
        if "runner" in rule:
            path = inside(task, rule["runner"])
            compile(path.read_text(), str(path), "exec")
    elif rule["kind"] == "regression":
        if not rule["test_patch"].startswith("diff --git ") or not rule["tests"] or not m["base_commit"]:
            raise ValueError("missing upstream regression tests")
    elif rule["kind"] != "shell" or not rule["command"]:
        raise ValueError("missing verifier")
    return m, rule, assets, prompt["problem_statement"]


def gaps(task, *, cache=PUBLIC, strategy="cold-grpo"):
    m, rule, assets, _ = validate_contract(task)
    e = m["execution"]
    reasons = []
    image = m["image"]
    if image["digest_type"] != "manifest" or not re.fullmatch(r"sha256:[a-f0-9]{64}", image["digest"]) or \
            not image["reference"].endswith("@" + image["digest"]):
        reasons.append("OCI manifest")
    if strategy == "setup-prefix" and not e.get("setup_probe"):
        reasons.append("setup probe")
    if strategy in ("beam-search", "mcts") and not e.get("stage_probe") and not (
            strategy == "beam-search" and stage_checks(task.name)):
        reasons.append("stage scorer")
    reasons.extend(e["requires"])
    for key in [u["cache_key"] for u in e["uploads"]] + rule.get("test_files", []):
        path = inside(cache, key)
        if not path.is_file() or ("bytes" in assets[key] and path.stat().st_size != assets[key]["bytes"]):
            reasons.append(Path(key).name)
    return reasons


def regression_tests(rule, base):
    """Materialize the official tests from the pinned tree only after the agent stops."""
    patch = rule["test_patch"].rstrip("\n")
    paths = re.findall(r"^\+\+\+ b/([^\n]+)$", patch, re.M)
    if (not isinstance(base, str) or not re.fullmatch("[0-9a-f]{40}", base)
            or not paths or len(paths) != patch.count("diff --git ") or "\nASB_PATCH\n" in patch
            or any(Path(p).is_absolute() or ".." in Path(p).parts
                   or not {"test", "tests"}.intersection(Path(p).parts[:-1]) for p in paths)):
        raise ValueError("expected a test-only regression patch against a pinned base")
    # A private index prevents a model edit to a test (or a staged solution)
    # from changing the oracle. Do not reset source files or installed packages.
    return f"""(
set -e
scratch=$(mktemp -d)
export GIT_INDEX_FILE="$scratch/index"
git read-tree {base}
git apply --cached --whitespace=nowarn - <<'ASB_PATCH'
{patch}
ASB_PATCH
git checkout-index --force -- {shlex.join(paths)}
rm -f -- "$GIT_INDEX_FILE"
rmdir "$scratch"
)
if [ "$?" -ne 0 ]; then exit 126; fi
{rule['tests']}"""


def verifier(task, rule, assets, cache, *, base=None):
    kind = rule["kind"]
    if kind == "script":
        code = inside(task, rule["path"]).read_text()
        return "HF_HUB_OFFLINE=1 python3 -I - <<'ASB_VERIFY'\n" + code + "\nASB_VERIFY"
    if kind == "shell":
        return rule["command"]
    if kind == "regression":
        return regression_tests(rule, base)
    lines = ["mkdir -p /tests || exit 126"]
    for key in rule["test_files"]:
        path = inside(cache, key)
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", path.name) or file_sha(path) != assets[key]["sha256"]:
            raise ValueError("untrusted verifier file")
        lines.append("printf %s " + shlex.quote(base64.b64encode(path.read_bytes()).decode()) +
                     " | base64 -d > /tests/" + path.name + " || exit 126")
    if task.name == "large-scale-text-editing":
        lines.append("python3 /tests/gen_large_csv.py input || exit 126")
    if "runner" in rule:
        code = inside(task, rule["runner"]).read_text()
        lines.append("HF_HUB_OFFLINE=1 python3 -I - <<'ASB_VERIFY'\n" + code + "\nASB_VERIFY")
    else:
        lines.append("python3 -m pytest -q /tests/test_outputs.py")
    return "\n".join(lines)


def admit(task, strategy, cache=PUBLIC):
    reasons = gaps(task, cache=cache, strategy=strategy)
    if reasons:
        raise ValueError(f"{task.name} is missing: " + ", ".join(reasons))
    m, rule, assets, prompt = validate_contract(task)
    e = m["execution"]
    if rule["kind"] == "regression":
        e["bootstrap"] = [*e["bootstrap"], isolate_checkout(e["cwd"], m["base_commit"])]
    command = verifier(task, rule, assets, cache, base=m.get("base_commit"))
    if rule.get("install"):
        command = rule["install"] + " || exit 126\n" + command
    policy = {}
    if strategy == "beam-search" and (checks := stage_checks(task.name)):
        policy["stage_checks"] = checks
    return dict(prompt=prompt, manifest=m, **policy, verify=dict(command="(cd " + shlex.quote(e["cwd"]) +
                " || exit 126\n" + command + "\n)", timeout=rule["timeout"], version=rule["version"],
                scope=rule["scope"]), uploads=resolve_uploads(e["uploads"], cache))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task")
    parser.add_argument("--cache", type=Path, default=PUBLIC)
    parser.add_argument("--fetch", action="store_true", help="fetch only pinned inputs, never use a model")
    args = parser.parse_args()
    tasks = [inside(ROOT / "tasks", args.task)] if args.task else sorted((ROOT / "tasks").glob("*"))
    for path in tasks:
        if args.fetch:
            from fetch_public_trajectories import Client
            m, rule, assets, _ = validate_contract(path)
            for key in [u["cache_key"] for u in m["execution"]["uploads"]] + rule.get("test_files", []):
                item = assets[key]
                Client(args.cache, timeout=120).get(item["url"], key, item["sha256"],
                                                  max_bytes=item.get("bytes", 512 * 1024 ** 2))
        print(json.dumps(dict(task_id=path.name, missing=gaps(path, cache=args.cache))))
