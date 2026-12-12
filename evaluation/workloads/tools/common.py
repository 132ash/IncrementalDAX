"""Shared, deterministic workload I/O. This module never executes trace commands."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parents[1]
sys.path.insert(0, str(REPO))
MAX_BYTES = 950 * 1024
PUBLIC_KINDS = {"public_hf_dataset", "public_github_repo"}


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def file_sha(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()


def check_size(path, limit=MAX_BYTES):
    if Path(path).stat().st_size >= limit:
        raise ValueError(f"file must be smaller than {limit} bytes: {path}")


def write_bytes(path, data):
    if len(data) >= MAX_BYTES:
        raise ValueError(f"file must be smaller than {MAX_BYTES} bytes: {path}")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_bytes() == data:
        return
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_bytes(data)
    temporary.replace(path)


def write_json(path, value):
    write_bytes(path, json_bytes(value))


def write_jsonl(path, steps):
    data = "".join(json.dumps(s, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n" for s in steps)
    write_bytes(path, data.encode())


def read_jsonl(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def inside(root, relative):
    """Reject traversal, absolute names and symlinks escaping an artifact root."""
    root = Path(root).resolve()
    path = (root / relative).resolve()
    if Path(relative).is_absolute() or not path.is_relative_to(root):
        raise ValueError(f"path escapes root: {relative}")
    return path


def action_key(step):
    # Shell comments/whitespace inside a command may be quoted or part of a
    # heredoc. Never strip them with a regex. Only outer whitespace is ignored.
    fields = ("tool", "command", "cwd", "path", "content_sha256", "tool_name", "arguments", "execution")
    value = {k: step[k] for k in fields if k in step}
    if "command" in value:
        value["command"] = value["command"].strip()
        value.pop("tool_name", None)
        extras = {k: v for k, v in value.pop("arguments", {}).items()
                  if k not in {"command", "i", "reason", "intent", "description"}}
        if extras:
            value["arguments"] = extras
    elif step["tool"] == "write_file":
        value.pop("arguments", None)
        value.pop("tool_name", None)
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def sequence_sha(steps):
    return sha256(json.dumps([action_key(s) for s in steps], separators=(",", ":")).encode())


def status_for(count):
    if count >= 8:
        return "public_multi_complete"
    if count >= 2:
        return "public_multi_partial"
    if count == 1:
        return "single_public_trace_only"
    return "fetch_pending_network"


def task_parser(description):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--root", type=Path, default=ROOT)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--task", action="append", help="exact task ID; repeat to select multiple")
    selection.add_argument("--group", choices=["A", "B1", "B2", "C"])
    selection.add_argument("--all", action="store_true")
    return parser


def task_dirs(args):
    paths = sorted((args.root / "tasks").glob("*/manifest.json"))
    selected = [p.parent for p in paths if
                (not args.task or p.parent.name in args.task) and
                (not args.group or read_json(p)["group"] == args.group)]
    if args.task and set(args.task) != {p.name for p in selected}:
        raise ValueError("unknown task selection")
    if not selected:
        raise ValueError("no manifest.json under tasks/")
    return selected


def public_entries(task):
    return [p for p in read_json(task / "provenance.json")["trajectories"]
            if p["split"] == "public_multi" and p["source_kind"] in PUBLIC_KINDS]


def refresh_registry(root=ROOT):
    entries = []
    for path in sorted((root / "tasks").glob("*/manifest.json")):
        manifest = read_json(path)
        provenance = read_json(path.parent / "provenance.json")["trajectories"]
        public = [p for p in provenance if p["split"] == "public_multi"]
        manifest["real_trajectory_count"] = len(public)
        manifest["legacy_trajectory_count"] = sum(p["split"] == "legacy_exp3" for p in provenance)
        manifest["multi_trajectory_status"] = status_for(len(public))
        write_json(path, manifest)
        trie = path.parent / "topologies/tvcache_trie.json"
        stats = read_json(trie)["stats"] if trie.exists() else None
        entries.append({k: manifest[k] for k in (
            "task_id", "group", "tier", "category", "benchmark", "multi_trajectory_status",
            "real_trajectory_count", "legacy_trajectory_count", "eligible_rollouts",
            "asb_config_ref", "legacy_moti_ref") } | {
                "manifest": str(path.relative_to(root)),
                "models": sorted({p["model_name"] for p in public}),
                "model_distribution": dict(sorted(Counter(p["model_name"] for p in public).items())),
                "source_distribution": dict(sorted(Counter(p["repo_id"] for p in public).items())),
                "upstream_outcomes": {"passed": sum(p["upstream_passed"] is True for p in public),
                                      "failed": sum(p["upstream_passed"] is False for p in public),
                                      "unreported": sum(p["upstream_passed"] is None for p in public)},
                "prefix_reuse_ratio": stats["prefix_reuse_ratio"] if stats else 0,
            })
    # Keep public/legacy statistics untouched; live policy campaigns are separate.
    for entry in entries:
        task = root / "tasks" / entry["task_id"]
        if any(p["split"] == "live_llm" for p in read_json(task / "provenance.json")["trajectories"]):
            from live_topologies import update_live_summary
            update_live_summary(task)
            manifest = read_json(task / "manifest.json")
            entry.update(live_trajectory_count=manifest["live_trajectory_count"], live_campaigns=manifest["live_campaigns"])
    lines = ["# 轨迹与任务输入缺口", "", "由任务清单和来源记录生成。公开条数独立于同策略在线采样。"
             "本机缓存检查使用 `python3 tools/task_inputs.py`。", "",
             "| 任务 | 公开 / 历史 | 已锁定上传文件 | 执行前尚需补齐 |",
             "| --- | ---: | ---: | --- |"]
    for entry in entries:
        manifest = read_json(root / entry["manifest"])
        execution = manifest.get("execution", {})
        missing = list(execution.get("requires", []))
        if manifest["image"]["digest_type"] != "manifest":
            missing.insert(0, "OCI manifest")
        if not execution:
            missing.append("v2 task contract")
        lines.append(f'| `{entry["task_id"]}` | {entry["real_trajectory_count"]} / '
                     f'{entry["legacy_trajectory_count"]} | {len(execution.get("uploads", []))} | '
                     f'{", ".join(missing) or "待 VM 验收"} |')
    lines += ["", "镜像、启动、网络隔离、准备阶段、分支重读和终态验收仍需逐任务在真实 VM 中确认。",
              "没有足够的合格分叉点时保留实际规模。禁止用公开或历史轨迹补足同策略样本数。", ""]
    write_bytes(root / "LIVE_SAMPLING_TODO.md", "\n".join(lines).encode())
    readme = root / "README.md"
    if readme.exists() and "<!-- WORKLOAD_STATS_START -->" in readme.read_text():
        count = sum(e["real_trajectory_count"] for e in entries)
        legacy = sum(e["legacy_trajectory_count"] for e in entries)
        section = [f"共 **{len(entries)} 项任务、{count} 条去重公开轨迹、{legacy} 条历史轨迹**。公开成功/失败标记来自上游，不表示已在本仓库重新验收。", "",
                   "| 任务 | 分组 | 公开 / 历史 | 模型数 | 前缀复用率 | 状态 |", "| --- | --- | ---: | ---: | ---: | --- |"]
        for entry in entries:
            name = entry["task_id"]
            section.append(f'| [{name}](tasks/{name}/manifest.json) | {entry["group"]} | {entry["real_trajectory_count"]} / {entry["legacy_trajectory_count"]} | {len(entry["models"])} | {entry["prefix_reuse_ratio"]:.2%} | `{entry["multi_trajectory_status"]}` |')
        section += ["", "<details>", "<summary>逐任务模型与上游结果分布</summary>", ""]
        for entry in entries:
            models = "; ".join(f"`{m}` × {c}" for m, c in entry["model_distribution"].items()) or "暂无公开轨迹"
            outcomes = entry["upstream_outcomes"]
            section.append(f'- **{entry["task_id"]}**：{models}。上游通过 / 失败 / 未报告：{outcomes["passed"]} / {outcomes["failed"]} / {outcomes["unreported"]}。')
        section += ["", "</details>"]
        before, rest = readme.read_text().split("<!-- WORKLOAD_STATS_START -->", 1)
        _, after = rest.split("<!-- WORKLOAD_STATS_END -->", 1)
        write_bytes(readme, (before + "<!-- WORKLOAD_STATS_START -->\n\n" + "\n".join(section) + "\n\n<!-- WORKLOAD_STATS_END -->" + after).encode())
    return entries
