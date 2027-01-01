#!/usr/bin/env python3
"""Actual CLI lifecycle and independent HTTP fork against the isolated node."""
import json
import os
from pathlib import Path
import subprocess
import time
import tomllib
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
ENV = dict(os.environ, XDG_CONFIG_HOME=str(ROOT / "runtime/cli"))
CREDS = tomllib.loads((ROOT / "runtime/cli/aenv/credentials").read_text())


def cli(*args):
    p = subprocess.run([str(ROOT / "build/integrated/cargo/release/aenv"), *args],
                       env=ENV, capture_output=True, text=True, timeout=180)
    if p.returncode:
        raise RuntimeError(p.stderr.strip())
    return p.stdout.strip()


def main():
    report = {"phase": "overlay_lifecycle", "passed": False, "steps": []}
    sandboxes = []
    try:
        parent = cli("start", "--cold", "-d", "--timeout", "600", "--cpu", "2",
                     "--memory", "512", "localhost:15000/idax/alpine:local")
        sandboxes.append(parent)
        output = cli("exec", parent, "--", "sh", "-c",
                     "uname -r; echo overlay_lifecycle-nonzero > /root/idax-m1.txt; cat /root/idax-m1.txt")
        assert "6.19.9" in output and "overlay_lifecycle-nonzero" in output, output
        report["steps"].append({"start_exec": output, "sandbox": parent})
        snapshot = cli("snapshot", "create", parent)
        report["steps"].append({"snapshot": snapshot})
        request = urllib.request.Request(CREDS["url"] + "/sandboxes/" + parent + "/fork",
            data=b'{"count":1}', headers={"X-API-Key": CREDS["api_key"], "Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=180) as response:
            data = json.load(response)
        assert len(data) == 1 and "sandbox" in data[0], "fork failed: " + str(data)
        child = data[0]["sandbox"]["sandboxID"]
        sandboxes.append(child)
        assert cli("exec", child, "--", "cat", "/root/idax-m1.txt") == "overlay_lifecycle-nonzero"
        report["steps"].append({"fork_exec": child})
        for sid in sandboxes[:]:
            cli("delete", sid)
            sandboxes.remove(sid)
        report["steps"].append({"stop": "all created sandboxes deleted"})
        report["passed"] = True
    except Exception as exc:
        report["error"] = str(exc)
        raise
    finally:
        for sid in sandboxes:
            try:
                cli("delete", sid)
            except Exception as exc:
                report.setdefault("cleanup_errors", []).append(str(exc))
        report["finished_unix"] = time.time()
        (ROOT / "results/overlay_lifecycle.json").write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
