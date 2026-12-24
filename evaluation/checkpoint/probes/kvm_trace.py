"""Trace ioctl entries for the diagnostic command and descendants in a private instance."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from uuid import uuid4


def trace(output, command, *, large=False):
    root = Path("/sys/kernel/tracing/instances") / ("h0-" + uuid4().hex)
    root.mkdir()
    event = root / "events/syscalls/sys_enter_ioctl"
    try:
        (root / "tracing_on").write_text("0")
        (root / "buffer_size_kb").write_text("2048")
        if large:
            # A busy build can issue >100k prefaults on one reader thread.
            # Enlarge only the private instance on this diagnostic's CPUs.
            for cpu in os.sched_getaffinity(0):
                (root / f"per_cpu/cpu{cpu}/buffer_size_kb").write_text("16384")
        for option in ("record-tgid", "event-fork"):
            (root / "options" / option).write_text("1")
        (root / "set_event_pid").write_text(str(os.getpid()))
        (event / "filter").write_text("cmd == 0x4028aee1 || cmd == 0xc040aed5 || cmd == 0xffffffffc040aed5")
        (event / "enable").write_text("1")
        (root / "tracing_on").write_text("1")
        result = subprocess.run(command)
        (root / "tracing_on").write_text("0")
        data = (root / "trace").read_text()
        entries, written = map(int, re.search(r"entries-in-buffer/entries-written:\s*(\d+)/(\d+)", data).groups())
        counts = {}
        for row in data.splitlines():
            if not row or row.startswith("#"):
                continue
            match = re.search(r"\(\s*(\d+)\)\s+\[.*sys_(?:enter_)?ioctl.*cmd: 0x(?:ffffffff)?(4028aee1|c040aed5)", row)
            if not match:
                raise ValueError("trace line missing TGID or ioctl number: " + row.split("arg:")[0])
            pid, op = match.groups()
            counts.setdefault(pid, {"4028aee1": 0, "c040aed5": 0})[op] += 1
        with output.open("x") as stream:
            json.dump(dict(entries=entries, written=written, counts=counts, rc=result.returncode), stream)
        if written != entries or entries != sum(sum(v.values()) for v in counts.values()):
            raise ValueError(f"incomplete trace ({entries}/{written} entries retained)")
        result.check_returncode()
    finally:
        (root / "tracing_on").write_text("0")
        (event / "enable").write_text("0")
        root.rmdir()


if __name__ == "__main__":
    large = sys.argv[1] == "--large"
    output, *command = sys.argv[2 if large else 1:]
    trace(Path(output), command, large=large)
