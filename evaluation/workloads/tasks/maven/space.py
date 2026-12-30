"""Attest the root filesystem reading in the Maven PaTR inventory."""
import json
import re

from evaluation.workloads.runner.events import canonical, check, identity


_AVAILABLE = re.compile(r"(?m)^--- disk space ---\n/ ([1-9][0-9]*)\n/ \1\n/ \1\nMounted Available\n")
_QUERY = "df -P /data /opt /root 2>/dev/null | awk 'NR==1 || NR>1 {print $6, $4}' | sort"
_VERSION = "root-statvfs-mib-v1"


def restore(op, view, original, measured):
    check(op["kind"] == "TOOL" and _QUERY in op["command"] and "replay_expected" not in op
          and not view["stdout_truncated"] and "stdout_sha256" not in view and not view["exit_code"],
          "invalid filesystem capacity inventory")
    match, = _AVAILABLE.finditer(view["stdout"])
    # There must be three identical df readings for /, exactly matching
    # statvfs in this RPC. Require the same whole MiB as the original VM.
    check(type(original) is int and type(measured) is int and measured == int(match[1])
          and measured // 1024 == original // 1024, "different root filesystem capacity")
    original_lines = match[0].replace("/ " + match[1] + "\n", f"/ {original}\n")
    return dict(view, stdout=view["stdout"][:match.start()] + original_lines + view["stdout"][match.end():])


def compile_space(path, graph, views):
    available = {}
    for wave in graph["waves"]:
        for branch in wave["paths"]:
            for op in branch["ops"]:
                if op["kind"] != "TOOL" or _QUERY not in op["command"]:
                    continue
                key = op["expected"]
                view = views[key]
                match, = _AVAILABLE.finditer(view["stdout"])
                value = available[key] = int(match[1])
                check(identity(restore(op, view, value, value)) == key, "different original df output")
    if not available:
        return
    data = canonical(dict(version=_VERSION, graph=graph["digest"], available=available)) + b"\n"
    if path.exists():
        check(path.read_bytes() == data, "different df proof")
    else:
        with path.open("xb") as out:
            out.write(data)


def attach(reader, graph, path):
    if not path.exists():
        return
    data = json.loads(path.read_bytes())
    check(path.read_bytes() == canonical(data) + b"\n" and data["graph"] == graph["digest"]
          and data["version"] == _VERSION and data["available"] and data["available"].keys() ==
          {op["expected"] for wave in graph["waves"] for p in wave["paths"] for op in p["ops"]
           if op["kind"] == "TOOL" and _QUERY in op["command"]}, "different df reader or graph")
    reader.update(digest=identity([reader["digest"], data]), available=data["available"])
