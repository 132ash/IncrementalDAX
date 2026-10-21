#!/usr/bin/env python3
"""Boot a disposable VM to check the available DAX test environment.

Formats only a newly-created regular file in a temporary directory. Does not
load modules, mount filesystems, or format block devices on the host.
"""
import argparse
import fcntl
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

PROJECT = Path(__file__).resolve().parents[2]


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", default="6.19.9+")
    parser.add_argument("--kernel", type=Path, default=PROJECT / "build/kernel-basic/arch/x86/boot/bzImage")
    parser.add_argument("--host-modules", action="store_true",
                        help="load installed host modules; only for a matching --kernel/--release")
    parser.add_argument("--accel", choices=("kvm", "tcg"), default="kvm")
    parser.add_argument("--log", type=Path, required=True)
    args = parser.parse_args()
    if args.accel == "kvm":
        fd = os.open("/dev/kvm", os.O_RDWR | os.O_CLOEXEC)
        try:
            assert fcntl.ioctl(fd, 0xAE00, 0) == 12, "unexpected KVM API"
            vm = fcntl.ioctl(fd, 0xAE01, 0)
            os.close(vm)
        finally:
            os.close(fd)

    temporary_root = PROJECT / "build/probes"
    temporary_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="probe-", dir=temporary_root) as temporary:
        work = Path(temporary)
        root = work / "root"
        for directory in ("bin", "dev", "proc", "sys", "mnt", "modules", "trace"):
            (root / directory).mkdir(parents=True)
        shutil.copy2("/usr/bin/busybox", root / "bin/busybox")
        for command in ("sh", "mount", "insmod", "sleep", "cat", "grep", "poweroff"):
            (root / "bin" / command).symlink_to("busybox")
        modules = Path("/lib/modules") / args.release / "kernel/drivers/nvdimm"
        if args.host_modules:
            for name in ("nd_btt", "nd_pmem", "nd_virtio", "virtio_pmem"):
                shutil.copy2(modules / (name + ".ko"), root / "modules")
        run("gcc", "-static", "-O2", "-Wall", "-Wextra", "-o", str(root / "probe"),
            str(Path(__file__).with_name("probe.c")))
        fixture = work / "fixture"
        fixture.mkdir()
        (fixture / "payload").write_bytes(b"A" * 4096 + b"B" * 4096)
        image = work / "pmem.raw"
        with image.open("wb") as stream:
            stream.truncate(128 * 1024 * 1024)
        run("mkfs.ext4", "-q", "-F", "-b", "4096", "-d", str(fixture), str(image))
        (root / "init").write_text("""#!/bin/sh
export PATH=/bin
fail() { echo DAX_ENV_FAIL; poweroff -f; exit 1; }
mount -t devtmpfs devtmpfs /dev || fail
mount -t proc proc /proc || fail
mount -t sysfs sysfs /sys || fail
for module in /modules/*.ko; do
    [ -f "$module" ] || continue
    insmod "$module" || fail
done
sleep 1
echo DEVICE_DAX
cat /sys/block/pmem0/queue/dax || fail
mount -t tracefs tracefs /trace || fail
echo 'dax_iomap_rw dax_iomap_fault' > /trace/set_ftrace_filter || fail
echo function > /trace/current_tracer || fail
mount -t ext4 -o ro,noload,dax=always /dev/pmem0 /mnt || fail
/probe || fail
echo 0 > /trace/tracing_on
cat /trace/trace
grep -q dax_iomap_rw /trace/trace || fail
grep -q dax_iomap_fault /trace/trace || fail
echo DAX_ENV_PASS
poweroff -f
""")
        (root / "init").chmod(0o755)
        entries = ["."] + [str(p.relative_to(root)) for p in sorted(root.rglob("*"))]
        initrd = work / "initrd.cpio"
        with initrd.open("wb") as stream:
            run("cpio", "-o", "-H", "newc", "--quiet", cwd=root,
                input=("\n".join(entries) + "\n").encode(), stdout=stream)
        args.log.parent.mkdir(parents=True, exist_ok=True)
        command = [
            "qemu-system-x86_64", "-machine", f"q35,accel={args.accel}",
            "-cpu", "host" if args.accel == "kvm" else "max",
            "-m", "2G,slots=2,maxmem=4G", "-smp", "2",
            "-kernel", str(args.kernel), "-initrd", str(initrd),
            "-append", "console=ttyS0 quiet panic=-1 nokaslr",
            "-nographic", "-no-reboot", "-nodefaults", "-serial", "stdio",
            "-monitor", "none", "-object",
            f"memory-backend-file,id=pmem0,share=on,mem-path={image},size=128M",
            "-device", "virtio-pmem-pci,memdev=pmem0",
        ]
        with args.log.open("wb") as stream:
            run(*command, stdout=stream, stderr=subprocess.STDOUT, timeout=120)
        output = args.log.read_text(errors="replace")
        if "DAX_ENV_PASS" not in output or "DAX_ENV_FAIL" in output:
            raise RuntimeError(f"DAX environment check failed; see {args.log}")
        print(f"PASS: stock ext4 DAX environment; log: {args.log}")
        print("Not A9 acceptance: no layered view, shared-page export, or modified filesystem tested.")


if __name__ == "__main__":
    main()
