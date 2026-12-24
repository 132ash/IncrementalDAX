"""Boot the same standard kernel with virtio-pmem and an optional fresh ext4 blk upper."""

import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from collections import Counter
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from evaluation.workloads.runner.events import check

from .guest import reference

HERE = Path(__file__).parent
KERNEL = Path("/boot/vmlinuz-" + os.uname().release)
MODULES = Path("/lib/modules") / os.uname().release / "kernel/drivers/nvdimm"
QEMU = "/usr/bin/qemu-system-x86_64"


def image(path, size, files=None):
    with path.open("xb") as handle:
        handle.truncate(size << 30)
    subprocess.run(
        [
            "mkfs.ext4",
            "-q",
            "-b",
            "4096",
            "-E",
            "lazy_itable_init=0,lazy_journal_init=0",
            *(["-d", files] if files else []),
            path,
        ],
        check=True,
    )


def initrd(tmp, binary, test):
    folder = tmp / "initrd"
    for part in ("bin", "dev", "proc", "sys", "trace", "lower", "upper", "merge"):
        (folder / part).mkdir(parents=True)
    for f in ("nd_btt", "nd_pmem", "nd_virtio", "virtio_pmem"):
        shutil.copy(MODULES / (f + ".ko"), folder)
    shutil.copy("/usr/bin/busybox", folder / "bin")
    shutil.copy(binary, folder / "fixture")
    shutil.copy(HERE / "pmem-init.sh", folder / "init")
    (folder / "init").chmod(0o755)
    (folder / "test").write_text(test + "\n")
    inputs = sorted(f.relative_to(folder) for f in folder.rglob("*"))
    archive = tmp / "init.cpio"
    with archive.open("xb") as out:
        subprocess.run(
            ["cpio", "--quiet", "-o", "-H", "newc"],
            cwd=folder,
            input="".join(str(f) + "\n" for f in inputs).encode(),
            stdout=out,
            check=True,
        )
    return archive


def boot(target, work, binary, lower, gib, test):
    args = [
        QEMU,
        "-machine",
        "q35,accel=kvm,mem-merge=off",
        "-cpu",
        "host",
        "-smp",
        "2",
        "-m",
        "8G,slots=4,maxmem=48G",
        "-nodefaults",
        "-nographic",
        "-no-reboot",
        "-nic",
        "none",
        "-serial",
        "stdio",
        "-kernel",
        KERNEL,
        "-initrd",
        initrd(work, binary, test),
        "-append",
        "console=ttyS0 quiet panic=-1 rdinit=/init transparent_hugepage=never",
        "-object",
        f"memory-backend-file,id=pm,size={gib}G,mem-path={lower},share=on,readonly=on,merge=off",
        "-device",
        "virtio-pmem-pci,memdev=pm",
    ]
    if test != "capacity":
        upper = work / "upper"
        image(upper, 2)
        args.extend(
            [
                "-drive",
                f"if=none,id=d,file={upper},format=raw,cache=none",
                "-device",
                "virtio-blk-pci,drive=d",
            ]
        )
    cg = Path("/sys/fs/cgroup") / ("file-io-" + uuid.uuid4().hex)
    cg.mkdir()
    try:
        (cg / "memory.max").write_text(str(61 << 29))
        (cg / "memory.swap.max").write_text("0")

        def enter():
            (cg / "cgroup.procs").write_text(str(os.getpid()))

        with target.open("xb") as log:
            start = time.monotonic_ns()
            subprocess.run(
                args, stdout=log, stderr=subprocess.STDOUT, preexec_fn=enter, timeout=90, check=True
            )
        return dict(
            boot_to_exit_ns=time.monotonic_ns() - start,
            peak=int((cg / "memory.peak").read_text()),
            events=(cg / "memory.events").read_text(),
            cpu=(cg / "cpu.stat").read_text(),
        )
    finally:
        cg.rmdir()


def parse(log, gib, op, size, refs):
    check(
        "IO SUCCESS" in log
        and "IO FAILURE" not in log
        and f"IO DEVICE {gib * 2**21} 1" in log
        and "dax=always" in log,
        "missing pmem or DAX",
    )
    log = log[log.index("IO SAMPLE initial") :]
    samples = {
        s[2]: s[3:] for line in log.splitlines() if line.startswith("IO SAMPLE ") and (s := line.split())
    }
    check(
        set(samples) == {"initial", "device", "mount", "after"}
        and all(len(v) == 5 for v in samples.values()),
        "missing memory samples",
    )
    entries = [json.loads(line) for line in log.splitlines() if line.startswith("{")]
    mounts = [line for line in log.splitlines() if re.search(r" /(lower|upper|merge) ", line)]
    check(
        any(" /lower ro," in m and " - ext4 /dev/pmem0 ro," in m and "dax=always" in m for m in mounts),
        "unexpected lower",
    )
    trace = log.split("IO TRACE\n")[1].split("IO END\n")[0]
    check(
        trace.count("register_pages:") == 1
        and not re.search(r"(?:overrun|dropped events):\s*[1-9]", trace),
        "missing registration or lost trace events",
    )
    measured = trace.split("tracing_mark_write: start")[1].split("tracing_mark_write: stop")[0]
    counter = Counter()
    for kind, val in re.findall(r"(cloned|spliced|direct_io): .*?bytes=(-?\d+)", measured):
        check(int(val) > 0 or kind == "cloned", "unsuccessful transfer")
        counter[kind] += int(val)
        counter[kind + "_calls"] += 1
    name = "f" + str(size)
    if op == "page" and size == 64:
        check(entries.pop(1)["probe"] == refs[name, op]["probe"], "wrong merged probes")
        probe = trace.split("tracing_mark_write: probe_begin")[1].split("tracing_mark_write: probe_end")[0]
        counter["post_dax_calls"] = probe.count("direct_io:")
    if op == "read":
        check(len(entries) == 1 and counter["direct_io"] == size << 20, "missing direct reads")
        expected = ["base"]
    else:
        check(
            "IO METACOPY N" in log
            and len(entries) == 4
            and len(mounts) == 3
            and any(" /upper rw," in m and " - ext4 /dev/vda rw" in m for m in mounts)
            and any(
                " /merge rw," in m
                and " - overlay overlay " in m
                and "lowerdir=/lower,upperdir=/upper/fs,workdir=/upper/work" in m
                for m in mounts
            ),
            "unexpected overlay",
        )
        check(
            measured.count("copy_data:") == 1
            and counter["spliced"] == size << 20
            and counter["direct_io"] == size << 20
            and counter["cloned"] < 0,
            "unresolved copy-up",
        )
        expected = [op, "base", op]
    for entry, version in zip(entries[-len(expected) :], expected, strict=True):
        check(
            entry["hashes"] == refs[name, version]["hashes"] and entry["mode"] == 0o640,
            "changed upper, lower or merged bytes",
        )
    return dict(
        size=size,
        gib=gib,
        op=op,
        samples=samples,
        mounts=mounts,
        entries=entries,
        registration=trace.count("register_pages:"),
        copy=measured.count("copy_data:"),
        counts=counter,
    )


def run(root, label, trials):
    binary = root / "fixture"
    check(re.fullmatch(r"[a-zA-Z0-9_-]+", label) and len(set(trials)) == len(trials), "invalid pmem trials")
    out = root / "pmem" / label
    out.mkdir(parents=True, mode=0o700)
    versions = [
        binary,
        KERNEL,
        Path(QEMU),
        HERE / "pmem-init.sh",
        HERE / "pmem.py",
        *(MODULES.glob("*.ko")),
    ]
    info = {f.name: sha256(f.read_bytes()).hexdigest() for f in versions}
    (out / "inputs.json").write_text(json.dumps(info))
    for trial in trials:
        if trial.startswith("cap"):
            gib, op, size = int(trial[3:]), "read", 128
        else:
            op, length = trial.split("-")
            gib, size = 2, int(length)
        check(
            gib in (2, 8, 32) and size in (4, 64, 128, 512) and op in ("open", "partial", "page", "read"),
            "bad fixture",
        )
        print(trial, flush=True)
        with TemporaryDirectory(dir=out) as temp:
            tmp, name = Path(temp), "f" + str(size)
            files = tmp / "files"
            files.mkdir()
            subprocess.run([binary, "make", files / name, str(size)], check=True)
            lower = tmp / "disk"
            image(lower, gib, files)
            original = subprocess.check_output(
                ["debugfs", "-R", "stat /" + name, lower], stderr=subprocess.DEVNULL, text=True
            )
            check(
                int(re.search(r"Blockcount: +(\d+)", original)[1]) >= size * 2048
                and "Uninit" not in original,
                "sparse or unwritten lower",
            )
            log = out / (trial + ".log")
            vm = boot(log, tmp, binary, lower, gib, "capacity" if op == "read" else f"{op} {size}")
            refs = reference(
                binary, tmp, {name: ("make", size)}, {name: [] if op == "read" else [op]}, 4, False
            )
            row = parse(log.read_text(), gib, op, size, refs)
            row.update(vm=vm, log=sha256(log.read_bytes()).hexdigest(), lower=original)
            (out / (trial + ".json")).write_text(json.dumps(row))
            print("PASS", row["counts"], row["copy"], flush=True)


if __name__ == "__main__":
    run(Path(sys.argv[1]).resolve(strict=True), sys.argv[2], sys.argv[3:])
