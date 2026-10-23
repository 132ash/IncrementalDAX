#!/usr/bin/env python3
"""Boot the project kernel and tools image with fresh, disposable test disks."""
import argparse
import fcntl
from datetime import datetime
from pathlib import Path
import subprocess
import sys
import time

PROJECT = Path(__file__).resolve().parents[2]


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=("basic", "kasan", "kcsan", "kcsan-strict"), default="basic")
    parser.add_argument("--interactive", action="store_true")
    parser.add_argument("--log", type=Path)
    parser.add_argument("--suite", choices=("environment", "a9", "a10", "a11", "a12", "a13"), default="environment")
    args = parser.parse_args()
    if args.suite != "environment":
        step = args.suite.upper()
        if args.interactive or args.log or args.profile == "kcsan-strict":
            parser.error(f"{step} uses steps/{step}/validation logs and basic/kasan/kcsan automatic tests")
        run(sys.executable, str(PROJECT / f"steps/{step}/run.py"), "--profile", args.profile)
        return
    kernel = PROJECT / f"build/kernel-{args.profile}/arch/x86/boot/bzImage"
    base = PROJECT / "runtime/images/guest-root.ext4"
    if not kernel.is_file() or not base.is_file():
        raise RuntimeError("Build the kernel and rootfs first; see linux/README.md")
    # Keep the shared lock alive for the VM lifetime. The builder takes it
    # exclusively before replacing the base image used by qcow2 overlays.
    base_lock = (base.parent / "rootfs.lock").open("a+")
    fcntl.flock(base_lock.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
    name = datetime.now().strftime("%Y%m%d-%H%M%S") + f"-{args.profile}-{time.time_ns() % 1000000}"
    work = PROJECT / "runtime/runs" / name
    work.mkdir(parents=True)
    run("qemu-img", "create", "-q", "-f", "qcow2", "-F", "raw", "-b", str(base), str(work / "root.qcow2"))
    for disk in ("test.raw", "scratch.raw"):
        with (work / disk).open("wb") as stream:
            stream.truncate(512 * 1024 * 1024)
    fixture = work / "fixture"
    fixture.mkdir()
    (fixture / "payload").write_bytes(b"A" * 4096 + b"B" * 4096)
    with (work / "pmem.raw").open("wb") as stream:
        stream.truncate(128 * 1024 * 1024)
    run("mkfs.ext4", "-q", "-F", "-b", "4096", "-d", str(fixture), str(work / "pmem.raw"))
    command = [
        "qemu-system-x86_64", "-machine", "q35,accel=kvm", "-cpu", "host",
        "-m", "4G,slots=2,maxmem=8G", "-smp", "4", "-kernel", str(kernel),
        "-append", "console=ttyS0 root=/dev/vda rw rootwait init=/sbin/dax-init "
        "panic=-1 nokaslr quiet" + (" dax.interactive=1" if args.interactive else ""),
        "-nographic", "-no-reboot", "-nodefaults", "-serial", "stdio", "-monitor", "none",
        "-drive", f"file={work / 'root.qcow2'},format=qcow2,if=virtio",
        "-drive", f"file={work / 'test.raw'},format=raw,if=virtio",
        "-drive", f"file={work / 'scratch.raw'},format=raw,if=virtio",
        "-object", f"memory-backend-file,id=pmem0,share=on,mem-path={work / 'pmem.raw'},size=128M",
        "-device", "virtio-pmem-pci,memdev=pmem0",
        "-netdev", "user,id=network0", "-device", "virtio-net-pci,netdev=network0",
        "-fsdev", f"local,id=host,path={PROJECT},security_model=none,readonly=on",
        "-device", "virtio-9p-pci,fsdev=host,mount_tag=host",
    ]
    print(f"Guest artifacts: {work}", flush=True)
    if args.interactive:
        run(*command)
    else:
        log = args.log or PROJECT / f"results/environment/guest-{args.profile}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("wb") as stream:
            run(*command, stdout=stream, stderr=subprocess.STDOUT, timeout=600)
        output = log.read_text(errors="replace")
        if "GUEST_ENV_PASS" not in output or "GUEST_ENV_FAIL" in output:
            raise RuntimeError(f"Guest environment check failed: {log}")
        print(f"PASS: {args.profile}; log: {log}")
        print("Environment verified, not A9-A13 implementation acceptance.")
    base_lock.close()


if __name__ == "__main__":
    main()
