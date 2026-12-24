"""Instrument a copy of the sealed-file fixture, never the performance fixture."""
from importlib import import_module
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from uuid import uuid4

p = import_module("improvements.standard-kvm.scripts.parity")
HERE = Path(__file__).resolve().parent
C = HERE.parents[2] / "evaluation/checkpoint/files/fixture.c"


def build(work, mode="split"):
    p.check(mode in ("split","graph"), "mode")
    src = C.read_text()
    header = "split_guest.h" if mode == "split" else "split_graph.h"
    guard = "" if mode == "split" else "if (!read_only) "
    for line, insert in [
        ("static unsigned long ns(void)", f'#include "{header}"\n\nstatic unsigned long ns(void)'),
        ("    unsigned long c = ns();", f"    {guard}marker(1);\n    unsigned long c = ns();"),
        ("    unsigned long d = ns();", "    unsigned long d = ns();\n    marker(2);"),
        ("    unsigned long e = ns();", "    marker(3);\n    unsigned long e = ns();"),
        ("    unsigned long f = ns();", f"    unsigned long f = ns();\n    {guard}marker(4);"),
        ('    printf("\\\"ino\\\":%lu,', '    if (!read_only) milestones();\n    printf("\\\"ino\\\":%lu,'),
    ]:
        p.check(src.count(line) == 1, "fixture changed: " + line)
        src = src.replace(line, insert)
    tmp = work/(mode+".c")
    tmp.write_text(src)
    subprocess.run(["gcc", "-O2", "-Wall", "-Werror", "-static", "-s", "-I", HERE,
                    tmp, "-lcrypto", "-o", work/mode], check=True)


def boot(output, cmd, writer):
    root = Path("/sys/kernel/tracing/instances") / ("idax-boot-" + uuid4().hex)
    root.mkdir()
    try:
        (root/"tracing_on").write_text("0")
        (root/"trace_clock").write_text("mono")
        (root/"buffer_size_kb").write_text("2048")
        for cpu in os.sched_getaffinity(0):
            (root/f"per_cpu/cpu{cpu}/buffer_size_kb").write_text("8192")
        for opt in ("record-tgid", "event-fork"):
            (root/"options"/opt).write_text("1")
        (root/"set_event_pid").write_text(str(os.getpid()))
        for name, rule in (
                ("kvm/kvm_exit", "exit_reason == 1 || exit_reason == 52 || exit_reason == 10"),
                ("kvm/kvm_cpuid", "function == 0x4f494404"),
                ("kvm/kvm_pio", "port == 0x3f8 && rw == 1"),
                ("sched/sched_process_exec", 'filename ~ "*/firecracker"'),
                ("syscalls/sys_enter_ioctl", "cmd == 0xae01 || cmd == 0xae41"),
                ("syscalls/sys_enter_openat", '__filename_val ~ "/etc/ssl/*" || __filename_val ~ "/usr/lib/ssl/*"')):
            event = root/"events"/name
            (event/"filter").write_text(rule)
            (event/"enable").write_text("1")
        (root/"tracing_on").write_text("1")
        with subprocess.Popen(cmd) as proc:
            while proc.poll() is None:
                if (writer/"tracing_on").read_text().strip() == "1":
                    if "func 4f494404 " in (root/"trace").read_text(errors="replace"):
                        break
                time.sleep(.004)
            (writer/"tracing_on").write_text("0")
            (root/"tracing_on").write_text("0")
            rc = proc.wait()
        output.write_text((root/"trace").read_text(errors="replace"))
        return rc
    finally:
        (root/"tracing_on").write_text("0")
        (root/"events/enable").write_text("0")
        root.rmdir()


def observe(out, command):
    """Limit recording to a private instance, our own descendants, and these two operations."""
    root = Path("/sys/kernel/tracing/instances") / ("idax-split-" + uuid4().hex)
    root.mkdir()
    event = root/"events/kvm"
    trigger = event/"kvm_cpuid/trigger"
    armed = False
    try:
        (root/"tracing_on").write_text("0")
        (root/"trace_clock").write_text("mono")
        (root/"buffer_size_kb").write_text("2048")
        for opt in ("record-tgid", "event-fork"):
            (root/"options"/opt).write_text("1")
        (root/"set_event_pid").write_text(str(os.getpid()))
        trigger.write_text("traceon if function == 0x4f494401")
        armed = True
        for name in ("kvm_cpuid", "kvm_exit", "kvm_entry", "kvm_page_fault"):
            (event/name/"enable").write_text("1")
        if out.stem.endswith("random"):
            rc = boot(out.with_suffix(".boot"), command, root)
            out.write_text((root/"trace").read_text(errors="replace"))
            p.check(rc == 0, "diagnostic failed")
            return
        perf, = Path("/usr/lib/linux-tools").glob("*/perf")
        cmd = [perf, "record", "-q", "--clockid", "mono", "-F", "997", "-e", "cycles:G",
               "-o", out.with_suffix(".perf"), "--", *command]
        with subprocess.Popen(cmd) as proc:
            # A traceon/off pair on one tracepoint is not supported. Only
            # the observer yields. The guest issues no sleeps or barriers.
            while proc.poll() is None:
                if (root/"tracing_on").read_text().strip() == "1":
                    if "func 4f494404 " in (root/"trace").read_text(errors="replace"):
                        break
                time.sleep(.004)
            (root/"tracing_on").write_text("0")
            rc = proc.wait()
        (root/"tracing_on").write_text("0")
        out.write_text((root/"trace").read_text(errors="replace"))
        p.check(rc == 0, "diagnostic failed")
    finally:
        (root/"tracing_on").write_text("0")
        (event/"enable").write_text("0")
        if armed:
            trigger.write_text("!traceon")
        root.rmdir()


def collect(root, name, label):
    p.check(name in ("A", "C", "FG") and label in ("write", "random"), "sample")
    arm = "A" if name == "A" else "C"
    cell = root / name
    lock = p.load(cell / "lock.json")
    instrument = root / "lock" / ("graph" if name == "FG" else "split")
    fixture = cell / "fixture"
    if p.sha(fixture) != p.sha(instrument):
        p.check(p.sha(fixture) == lock["fixture"] and not (cell / "files").exists(), "fixture")
        shutil.copyfile(instrument, fixture)
    if name == "FG":
        p.stage(root, cell, label, "file-io", "time-" + label, arm, label)
    else:
        trace = root / "meta" / f"{arm}-{label}.trace"
        cmd = [*p.run.PIN, "/usr/bin/python3", "-B", "-m", "improvements.standard-kvm.tests.split",
               "trace", trace, p.paired.RUN, "file-io", cell, "time-" + label, arm, label]
        with trace.with_suffix(".log").open("xb") as f:
            subprocess.run(cmd, check=True, stdout=f, stderr=-2)
    row, result = p.audit(cell, arm, 0, label, dict(lock, fixture=p.sha(instrument)))
    print(name, label, row["write_io_ns"], row["write_fsync_ns"], result["lifecycle"][0]["start_request_ns"])


def locks(root, baseline, tune):
    stock = p.after.stock(root, baseline)
    current = {"C": p.after.candidate(stock, "tuned-buffered"), "A": p.config(root, baseline)["A"]}
    ref = p.load(tune / "final.json")["locks"]
    p.check(current == {"C": ref["tuned-buffered"], "A": ref["A"]}, "baseline drift")
    return current


def series(root, baseline, tune):
    """Reproduce successful diagnostics in a new, dedicated root on the same boot."""
    current = locks(root, Path(baseline), Path(tune))
    cells = {}
    try:
        for name, case in (("C", "write"), ("A", "write"), ("A", "random"), ("C", "random"),
                           ("FG", "write"), ("FG", "random")):
            if name not in cells:
                arm = "A" if name == "A" else "C"
                cell = p.prepare(root, name, arm, current[arm])
                cells[name] = cell, arm
                (cell / "lock.json").write_bytes(p.run.canonical(current[arm]))
            collect(root, name, case)
    finally:
        for name, (cell, arm) in cells.items():
            p.release(cell, arm)
            fixture = cell / "fixture"
            instrument = root / "lock" / ("graph" if name == "FG" else "split")
            if p.sha(fixture) == p.sha(instrument):
                fixture.unlink()


if __name__ == "__main__":
    mode, path, *args = sys.argv[1:]
    {"series": series, "build": build, "trace": lambda f, *argv: observe(f, argv)}[mode](Path(path), *args)
