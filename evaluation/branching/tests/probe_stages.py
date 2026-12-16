"""Check public preparation and score transitions in disposable offline containers.

This smoke test uses no model, VM, terminal verifier or performance counters.
Load the locked images in Podman first. Only the two inexpensive tasks run here.
"""
import argparse
import json
from pathlib import Path
import shlex
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent / "workloads/tools"))
from common import read_json
from task_inputs import admit

EXPECTED = {
    "mozilla__pdf.js-20957": {"gulp", "api-view-box"},
    "build-cython-ext": {"chelpers", "ccomplexity", "cinvariants"},
}


def run(task, output):
    workloads = ROOT.parent / "workloads"
    contract = admit(workloads / "tasks" / task, "beam-search")
    manifest = contract["manifest"]
    execution = manifest["execution"]
    image = manifest["image"]["reference"]
    prefix = read_json(workloads / "profiles/v2/dag4.json")[task]["prefix"]
    lines = ["set -eo pipefail"] + ["(\n" + item + "\n)" for item in execution["bootstrap"]]
    expected = []
    for phase in ("initial", "prepared"):
        if phase == "prepared":
            lines.extend(prefix)
            if task == "mozilla__pdf.js-20957":
                lines.append("./node_modules/.bin/gulp unittestcli 2>&1 | tail -n 6")
        for check in contract["stage_checks"]:
            label = f'{phase}/{check["id"]}'
            lines.append(f'if {check["command"]}; then rc=0; else rc=$?; fi; echo "probe {label} $rc"')
            rc = 0 if phase == "prepared" and check["id"] in EXPECTED[task] else 1
            expected.append(f"probe {label} {rc}")
    args = ["podman", "run", "--pull=never", "--rm", "--network=none",
            "--workdir", execution["cwd"]]
    for k, v in execution.get("env", {}).items():
        args.extend(["--env", f"{k}={v}"])
    args.extend([image, "bash", "-c", "\n".join(lines)])
    process = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    actual = [line for line in process.stdout.splitlines() if line.startswith("probe ")]
    passed = process.returncode == 0 and actual == expected
    data = dict(task_id=task, status="PASS" if passed else "FAIL", scope="offline container smoke",
                invocation=shlex.join(args), exit_code=process.returncode, expected=expected,
                actual=actual, log=process.stdout)
    (output / (task + ".json")).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    print(task, data["status"], actual, flush=True)
    return passed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    sys.exit(int(not all([run(task, args.output) for task in EXPECTED])))
