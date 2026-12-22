"""Correctness only. Verify KSM on each owned VMM on a shared machine."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from evaluation.shale.tests import smoke
from evaluation.shale.src import vm
from evaluation.workloads.runner.events import check


@contextmanager
def isolated(*args):
    with vm.start(*args) as process:
        def unmerged():
            state = dict(line.replace(":", "").split() for line in
                         Path(f"/proc/{process.pid}/ksm_stat").read_text().splitlines())
            check(state["ksm_merge_any"] == state["ksm_mergeable"] == "no"
                  and state["ksm_merging_pages"] == "0", "prototype VMM is mergeable")
        unmerged()
        yield process
        unmerged()


def verify(directory):
    build = json.loads((smoke.BUILD / "manifest.json").read_bytes())
    for f in (vm.FIRECRACKER, smoke.KERNEL, smoke.HERE / "layers.rs", smoke.HERE / "build.py"):
        check(smoke.digest(f) == build["sha256"][f.name], "stale prototype")
    smoke.start = isolated
    smoke.fixture(directory)
    config = smoke.config(directory, True)
    run = directory / "seal"
    run.mkdir()
    parent = run / "parent"
    rows = [smoke.execute(run, "parent", "0", "P", config, keep=True)]
    original = [smoke.digest(parent / f) for f in ("upper.raw", "memory", "index/index.bin")]
    with ThreadPoolExecutor(2) as pool:
        jobs = [pool.submit(smoke.execute, run, branch, "P", branch, config, parent, keep)
                for branch, keep in (("T", True), ("B", False))]
        rows.extend(job.result() for job in jobs)
    check(max(r["executable_ns"] for r in rows[1:]) < min(r["exit_ns"] for r in rows[1:]),
          "successors did not overlap")
    rows.append(smoke.execute(run, "grandchild", "T", "G", config, run / "T"))
    check(len({r["upper_inode"] for r in rows}) == 4 and all(
        rows[i]["parent_ram_inode"] == rows[p]["ram_inode"] for i, p in ((1, 0), (2, 0), (3, 1))),
        "changed RAM lineage or shared writable disk")
    check(original == [smoke.digest(parent / f) for f in ("upper.raw", "memory", "index/index.bin")],
          "prototype parent changed")
    return dict(build=build, runs=rows, parent_sha256=original)


if __name__ == "__main__":
    root = Path(sys.argv[1]).resolve(strict=True)
    with TemporaryDirectory(dir=root) as work:
        result = verify(Path(work))
    with (root / "prototype.json").open("x") as receipt:
        json.dump(result, receipt)
    print("PASS", [(r["name"], r["copy_up_count"]) for r in result["runs"]])
