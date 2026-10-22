#!/usr/bin/env python3
"""Root helper: confine natural reclaim to this test's QEMU cgroup.

No global drop_caches, host memory stress, or permanent pinning is used.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def counters(group):
    return dict((k, int(v)) for k, v in
                (line.split() for line in (group / "memory.stat").read_text().splitlines()))


def main():
    action, name, *pids = sys.argv[1:]
    assert name.startswith("idax-a9-") and name.replace("-", "").isalnum()
    group = Path("/sys/fs/cgroup") / name
    if action == "setup":
        group.mkdir()
        (group / "memory.max").write_text(str(2 << 30))
        (group / "memory.swap.max").write_text("0")
        for pid in pids:
            assert pid.isdecimal()
            (group / "cgroup.procs").write_text(pid)
    elif action == "stress":
        before = counters(group)
        current = int((group / "memory.current").read_text())
        (group / "memory.high").write_text(str(current + (8 << 20)))
        code = """import mmap, os, sys, time
from pathlib import Path
Path(sys.argv[1], 'cgroup.procs').write_text(str(os.getpid()))
m = mmap.mmap(-1, 96 << 20)
for i in range(0, len(m), 4096):
    m[i] = 1
time.sleep(30)
"""
        child = subprocess.Popen([sys.executable, "-c", code, str(group)])
        try:
            # The allocator exceeds memory.high; the kernel scans this group
            # while both guests are idle with live DAX PTEs.
            time.sleep(8)
            after = counters(group)
            events = (group / "memory.events").read_text()
            assert after.get("pgscan", 0) > before.get("pgscan", 0), (before, after)
            assert after.get("pgsteal", 0) > before.get("pgsteal", 0), (before, after)
            assert "oom_kill 0" in events, events
            print(json.dumps({"before": before, "after": after, "events": events}))
        finally:
            (group / "memory.high").write_text("max")
            child.terminate()
            child.wait(timeout=20)
    elif action == "cleanup":
        group.rmdir()
    else:
        raise ValueError(action)


if __name__ == "__main__":
    main()
