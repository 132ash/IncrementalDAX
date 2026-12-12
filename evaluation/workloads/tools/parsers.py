"""Lossless action extraction from explicitly supported public trace formats.

Unknown tools are retained as tool_call records, never translated into invented
shell commands. Token usage is charged once per assistant turn, even when the
turn contains several tool calls. Original arguments are retained for replay.
"""
from __future__ import annotations

import json
import math
import re
from functools import lru_cache

from common import sha256


def tokens_for(message, usage=None):
    usage = usage or message.get("usage") or message.get("usage_metadata") or message.get("metrics") or {}
    for key in ("completion_tokens", "output_tokens", "outputTokens", "output"):
        if isinstance(usage.get(key), int) and not isinstance(usage[key], bool):
            return usage[key], "exact", "assistant_turn_once"
    text = json.dumps({k: message[k] for k in ("content", "message", "tool_calls") if k in message},
                      ensure_ascii=False, separators=(",", ":"))
    if text != "{}":
        return math.ceil(len(text) / 4), "char_estimated", "assistant_turn_once"
    return None, "unavailable", "not_recorded"


def shared_tokens(tokens):
    return tokens if tokens[0] is None else (0, tokens[1], "shared_turn_already_counted")


def action(name, arguments, *, turn, locator, cwd, tokens, execution="tool_session", exit_code=None):
    if isinstance(arguments, str):
        arguments = json.loads(arguments)
    if not isinstance(arguments, dict):
        raise ValueError("tool arguments must be an object")
    count, source, basis = tokens
    step = dict(tool="tool_call", tool_name=name, arguments=arguments, cwd=cwd,
                expected_exit_code=exit_code, output_tokens=count, token_source=source, token_basis=basis,
                source_turn_index=turn, source_locator=locator, execution={"mode": execution})
    if name in ("bash", "run_shell", "execute_bash_command", "execute_bash", "terminal", "bash_command") and isinstance(arguments.get("command"), str):
        step.update(tool="bash", command=arguments["command"])
    elif isinstance(arguments.get("keystrokes"), str):
        # Includes empty waits and Ctrl-C. Do not reinterpret these as bash.
        step["tool"] = "terminal_input"
    elif name in ("write", "write_file") and isinstance(arguments.get("content"), str) and isinstance(arguments.get("path", arguments.get("file_path")), str):
        step.update(tool="write_file", path=arguments.get("path", arguments.get("file_path")),
                    content_inline=arguments["content"], content_sha256=sha256(arguments["content"].encode()))
    elif name in ("read", "read_file"):
        step["tool"] = "read_file"
    return step


def finalized(steps, model, params=None, notes=None):
    if not steps:
        raise ValueError("no recorded executable tool calls found")
    for index, step in enumerate(steps, 1):
        step["step_id"] = index
    return steps, {"model_name": model or "unreported", "sampling_params": params or {}, "notes": notes or []}


def messages_actions(messages, *, cwd=None, execution="tool_session", prefix=""):
    if isinstance(messages, str):
        messages = json.loads(messages)
    steps = []
    results = {m.get("tool_call_id"): m for m in messages if m.get("role") == "tool"}
    for i, message in enumerate(messages):
        if message.get("role") != "assistant":
            continue
        tokens = tokens_for(message, (message.get("metadata") or {}).get("usage"))
        for j, call in enumerate(message.get("tool_calls") or []):
            fn = call.get("function", {})
            name = fn if isinstance(fn, str) else fn.get("name", call.get("name"))
            args = call.get("arguments") if isinstance(fn, str) else fn.get("arguments", call.get("arguments"))
            if call.get("parse_error"):
                # A malformed call was not executed; retaining it as a generic
                # record would make it look executable.
                raise ValueError("upstream contains an unparseable tool call")
            observation = results.get(call.get("id"), {})
            code = re.search(r"<returncode>(-?\d+)</returncode>", str(observation.get("content", "")))
            steps.append(action(name, args, turn=i, locator=prefix + f"/messages/{i}/tool_calls/{j}", cwd=cwd,
                execution=execution, tokens=tokens if j == 0 else shared_tokens(tokens),
                exit_code=int(code[1]) if code else None))
    return steps


def parse_miniswe(raw, **_):
    data = json.loads(raw)
    config = data.get("info", {}).get("config", {})
    model = config.get("model", {})
    steps = messages_actions(data["messages"], cwd=config.get("environment", {}).get("cwd"), execution="subshell")
    result, metadata = finalized(steps, model.get("model_name"), model.get("model_kwargs", {}))
    metadata["upstream_passed"] = data.get("info", {}).get("resolved")
    metadata["task_id"] = data.get("instance_id")
    return result, metadata


def unjson(value):
    for _ in range(3):
        if not isinstance(value, str):
            break
        try:
            value = json.loads(value)
        except ValueError:
            break
    return value


@lru_cache(maxsize=4)
def parquet_group(path, group, columns):
    import pyarrow.parquet as pq
    return pq.ParquetFile(path).read_row_group(group, columns=list(columns)).to_pylist()


def parse_file(path, parser):
    if not parser.startswith("parquet_"):
        return parse(path.read_bytes(), parser)
    import pyarrow.parquet as pq
    format_name, row_index = parser.split("@")
    row_index = int(row_index)
    columns = {"parquet_yoon_v1": ("task_name", "model", "agent", "trial_id", "steps", "reward"),
               "parquet_openhands_v1": ("instance_id", "run_id", "messages", "resolved"),
               "parquet_coderforge_v1": ("trajectory_id", "run_id", "messages", "reward", "ds")}[format_name]
    file = pq.ParquetFile(path)
    local = row_index
    for group in range(file.num_row_groups):
        count = file.metadata.row_group(group).num_rows
        if local < count:
            row = parquet_group(str(path), group, columns)[local]
            break
        local -= count
    else:
        raise ValueError("Parquet row index out of range")
    prefix = f"/rows/{row_index}"
    if format_name == "parquet_yoon_v1":
        data = unjson(row["steps"])
        if not data:
            raise ValueError("this trial publishes no steps")
        # Its compact ATIF projection omits file-edit payloads and some tool
        # arguments. Only mini-swe-agent's complete shell-only records can be
        # admitted; a path-only Write/Edit record is never reconstructed.
        if row["agent"] != "mini-swe-agent":
            raise ValueError("condensed non-shell agent record omits tool inputs")
        steps = []
        for i, message in enumerate(data):
            if message.get("src") != "agent":
                continue
            calls = message.get("tools") or []
            text = message.get("msg") or ""
            tokens = ((None, "unavailable", "not_recorded") if re.fullmatch(r"\$\d+", text)
                      else (math.ceil(len(text) / 4), "char_estimated", "assistant_turn_once"))
            for j, call in enumerate(calls):
                command = call.get("cmd")
                if call.get("fn") != "bash_command" or not isinstance(command, str) or re.search(r"(?m)^\$\d+$", command):
                    raise ValueError("incomplete compact tool payload / unresolved string reference")
                observed = re.search(r"<returncode>(-?\d+)</returncode>", message.get("obs") or "")
                steps.append(action("bash_command", {"command": command}, turn=i,
                    locator=prefix + f"/steps/{i}/tools/{j}", cwd=None, execution="subshell",
                    tokens=tokens if j == 0 else shared_tokens(tokens),
                    exit_code=int(observed[1]) if observed else None))
        steps, metadata = finalized(steps, row["model"], {"trial_id": row["trial_id"], "agent": row["agent"]},
            ["Only complete shell-only mini-swe-agent trials accepted from the compact public projection; missing edit payloads and unresolved command references are rejected.",
             "Upstream task revision/cwd is not recorded here; validate environment compatibility before replay. Per-turn usage is unavailable, so assistant msg characters/4 is used."])
    else:
        data = unjson(row["messages"])
        steps = messages_actions(data, cwd=None, prefix=prefix)
        model = row["run_id"].split("_maxiter", 1)[0] if format_name == "parquet_openhands_v1" else "CoderForge-Preview-32B"
        steps, metadata = finalized(steps, model, {"run_id": row["run_id"]})
    metadata["upstream_passed"] = row.get("resolved") if "resolved" in row else row.get("reward") == 1
    metadata["task_id"] = (row.get("task_name") or row.get("instance_id") or row["trajectory_id"].rsplit("_run", 1)[0])
    return steps, metadata


def parse_omp(raw, **_):
    rows = [json.loads(line) for line in raw.decode().splitlines() if line.strip()]
    cwd = next((r["cwd"] for r in rows if r.get("type") == "session" and "cwd" in r), None)
    results = {r.get("message", {}).get("toolCallId"): r["message"] for r in rows
               if r.get("type") == "message_end" and r.get("message", {}).get("role") == "toolResult"}
    steps, models = [], set()
    for i, row in enumerate(rows):
        message = row.get("message", {})
        if row.get("type") != "message_end" or message.get("role") != "assistant":
            continue
        models.add(message.get("model", "unreported"))
        tokens = tokens_for(message)
        first = True
        for j, block in enumerate(message.get("content", [])):
            if block.get("type") != "toolCall":
                continue
            result = results.get(block.get("id"), {})
            code = result.get("details", {}).get("exitCode")
            if not isinstance(code, int):
                code = None
            steps.append(action(block["name"], block["arguments"], turn=i,
                locator=f"/lines/{i}/message/content/{j}", cwd=cwd,
                tokens=tokens if first else shared_tokens(tokens), exit_code=code))
            first = False
    return finalized(steps, ", ".join(sorted(models)))


def parse_dsh(raw, **_):
    rows = [json.loads(line) for line in raw.decode().splitlines() if line.strip()]
    cwd = next((r["cwd"] for r in rows if r.get("type") == "session" and "cwd" in r), None)
    steps, tokens, models, params = [], (None, "unavailable", "not_recorded"), set(), {}
    for i, row in enumerate(rows):
        data = row.get("data", {})
        if row.get("type") == "request/header":
            params = data.get("header", {}).get("config", {})
        if row.get("type") == "assistant/message":
            tokens = tokens_for(data.get("message", {}), data.get("usage"))
            models.add(data.get("message", {}).get("source", {}).get("model", "unreported"))
        if row.get("type") == "tool/call":
            steps.append(action(data["name"], data["arguments"], turn=i,
                                locator=f"/lines/{i}/data", cwd=cwd, tokens=tokens))
            tokens = shared_tokens(tokens)
    return finalized(steps, ", ".join(sorted(models)), params)


def parse_envbench(raw, **_):
    rows = [json.loads(line) for line in raw.decode().splitlines() if line.strip()]
    steps, models = [], set()
    for i, row in enumerate(rows):
        for j, wrapped in enumerate(row.get("messages", [])):
            if wrapped.get("message_type") != "ai":
                continue
            message = wrapped["message_content"]
            models.add(wrapped.get("response_metadata", {}).get("model_name", "unreported"))
            tokens = tokens_for(message, wrapped.get("response_metadata", {}).get("token_usage"))
            for k, call in enumerate(message.get("tool_calls", [])):
                steps.append(action(call["name"], call["args"], turn=i,
                    locator=f"/lines/{i}/messages/{j}/message_content/tool_calls/{k}", cwd=None,
                    tokens=tokens if k == 0 else shared_tokens(tokens)))
    return finalized(steps, ", ".join(sorted(models)), notes=["Initial cwd is not declared in this transcript; tool session state must be preserved."])


def parse_atif(raw, **_):
    data = json.loads(raw)
    steps = []
    for i, message in enumerate(data["steps"]):
        if message.get("source") != "agent":
            continue
        tokens = tokens_for(message)
        for j, call in enumerate(message.get("tool_calls", [])):
            steps.append(action(call["function_name"], call["arguments"], turn=i,
                locator=f"/steps/{i}/tool_calls/{j}", cwd=None, execution="persistent_terminal",
                tokens=tokens if j == 0 else shared_tokens(tokens)))
    return finalized(steps, data.get("agent", {}).get("model_name"), data.get("agent", {}).get("extra", {}))


def parse_repolauch(raw, **_):
    text = raw.decode()
    # A response may repeat the same <command> several times. There is one
    # tool execution per AI Message -> Human Message/Observation exchange.
    chunks = list(re.finditer(r"=+ Ai Message =+(.*?)(?==+ (?:Ai|Human) Message =+|\Z)", text, re.S))
    steps = []
    for chunk in chunks:
        body = chunk.group(1)
        commands = re.findall(r"Action: <command>(.*?)</command>", body, re.S)
        if not commands:
            continue
        if len(set(commands)) != 1:
            raise ValueError("ambiguous RepoLaunch action block; needs an explicit parser")
        usage = re.search(r"output tokens: (\d+)", body)
        tokens = (int(usage[1]), "exact", "assistant_turn_once") if usage else (math.ceil(len(body) / 4), "char_estimated", "assistant_turn_once")
        rest = text[chunk.end():]
        observation = rest.split("Ai Message", 1)[0]
        code = re.search(r"exit code: (-?\d+)", observation)
        line = text[:chunk.start()].count("\n")
        steps.append(action("bash", {"command": commands[-1]}, turn=line,
                     locator=f"/text/offset/{chunk.start()}", cwd="/testbed", execution="persistent_terminal",
                     tokens=tokens, exit_code=int(code[1]) if code else None))
    return finalized(steps, "unreported", notes=["setup.log does not identify the model; repeated identical commands inside one AI message are not separate executions."])


PARSERS = {"miniswe_v1": parse_miniswe, "omp_v1": parse_omp, "dsh_v1": parse_dsh, "envbench_v1": parse_envbench,
           "atif_v1": parse_atif, "repolaunch_v1": parse_repolauch}


def parse(raw, parser, **kwargs):
    if parser not in PARSERS:
        raise ValueError(f"unsupported parser: {parser}")
    return PARSERS[parser](raw, **kwargs)
