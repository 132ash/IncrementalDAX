"""Build and run the single-page module diagnostic in a disposable KVM L1."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory

STAGE = Path(__file__).resolve().parents[1]
REPO = STAGE.parents[1]
SANDBOX = REPO / "IDAX_sandbox"
KERNEL = SANDBOX / "build/integrated/kernel-host"
IMAGE = KERNEL / "arch/x86/boot/bzImage"
RELEASE = "6.19.9-idax-firecracker-host"
SOURCES = ("ownership_test.c", "exercise.c", "protocol.h")

INIT = """#!/bin/sh
export PATH=/bin
diagnose() {
    mount -t devtmpfs devtmpfs /dev || return 1
    mount -t proc proc /proc || return 1
    mount -t sysfs sysfs /sys || return 1
    echo "IDAX_L1 $(uname -r)"
    test -c /dev/kvm || return 1
    test "$(cat /sys/module/kvm/parameters/allow_unsafe_mappings)" = N || return 1
    insmod /ownership_test.ko || return 1
    echo IDAX_LOADED
    /exercise
    status=$?
    rmmod ownership_test || return 1
    test ! -e /sys/module/ownership_test || return 1
    echo IDAX_UNLOADED
    return "$status"
}
if diagnose; then echo IDAX_DONE; else echo IDAX_FAILED; fi
poweroff -f
"""


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def build(work, log, hashes):
    def run(*args, **kwargs):
        print("+", *args, file=log, flush=True)
        subprocess.run(args, check=True, cwd=kwargs.pop("cwd", work),
                       stderr=log, stdout=kwargs.pop("stdout", log), **kwargs)

    obj, module, root = (work / name for name in ("kernel", "module", "initramfs"))
    obj.mkdir()
    module.mkdir()
    for name in ("bin", "dev", "proc", "sys"):
        (root / name).mkdir(parents=True)
    for name in SOURCES:
        shutil.copyfile(STAGE / "tests/host" / name, module / name)
        hashes[name] = digest(module / name)
    (module / "Makefile").write_text("obj-m := ownership_test.o\n")
    shutil.copyfile(KERNEL / ".config", obj / ".config")
    make = ["make", "-s", "-C", SANDBOX / "vendor/linux", f"O={obj}", "-j4"]
    run(*make, "olddefconfig")
    run(*make, "modules_prepare")
    # The Ubuntu packaging revision is descriptive. Check GCC_VERSION,
    # every other config line and the kernel release without substitutions.
    def config(tree):
        lines = (tree / ".config").read_text().splitlines()
        compiler, = [line for line in lines if line.startswith("CONFIG_CC_VERSION_TEXT=")]
        print(compiler, file=log)
        return [line for line in lines if line != compiler]

    hashes["module.config"] = digest(obj / ".config")
    if (config(obj) != config(KERNEL) or
            (obj / "include/config/kernel.release").read_text().strip() != RELEASE):
        subprocess.run(["diff", "-u", KERNEL / ".config", obj / ".config"], stdout=log)
        raise RuntimeError("L1 module build differs from the installed kernel configuration")
    shutil.copyfile(KERNEL / "vmlinux.symvers", obj / "Module.symvers")
    run(*make, f"M={module}", "modules")
    shutil.copyfile(module / "ownership_test.ko", root / "ownership_test.ko")
    run("gcc", "-static", "-O2", "-Wall", "-Wextra", "-Werror", module / "exercise.c",
        "-o", root / "exercise")
    shutil.copy2("/usr/bin/busybox", root / "bin/busybox")
    for applet in ("sh", "mount", "uname", "cat", "insmod", "rmmod", "poweroff"):
        (root / "bin" / applet).symlink_to("busybox")
    (root / "init").write_text(INIT)
    (root / "init").chmod(0o755)
    for name in ("init", "bin/busybox", "ownership_test.ko", "exercise"):
        hashes[name] = digest(root / name)
    archive = work / "initrd.cpio"
    entries = "".join(f"{p.relative_to(root)}\n" for p in sorted(root.rglob("*")))
    with archive.open("wb") as output:
        run("cpio", "-o", "-H", "newc", "--quiet", "--owner=0:0", cwd=root,
            input=entries.encode(), stdout=output)
    hashes[archive.name] = digest(archive)
    return archive


def inspect(console, report):
    lines = console.splitlines()
    results = [line for line in lines if line.startswith("IDAX_TEST_OK")]
    markers = [f"IDAX_L1 {RELEASE}", "IDAX_LOADED", *results, "IDAX_UNLOADED", "IDAX_DONE"]
    report["exercise"] = results
    report["unloaded"] = lines.count("IDAX_UNLOADED") == 1
    report["power_down"] = "reboot: Power down" in console
    report["kernel_fault"] = bool(re.search(
        r"BUG:|WARNING: CPU:|Oops:|Call Trace:|Kernel panic|general protection fault|"
        r"soft lockup|hard LOCKUP|KASAN:|UBSAN:|refcount_t:|Bad page state", console))
    if (report["qemu_exit"] != 0 or not report["power_down"] or report["kernel_fault"]
            or len(results) != 1 or "IDAX_FAILED" in lines
            or any(lines.count(m) != 1 for m in markers)
            or [lines.index(m) for m in markers] != sorted(lines.index(m) for m in markers)):
        raise RuntimeError("L1 diagnostic incomplete or failed, see private host.log")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path, help="new private directory outside the checkout")
    batch = parser.parse_args().batch.resolve()
    if batch.is_relative_to(REPO) or os.geteuid() == 0:
        parser.error("run as an ordinary user with an external batch directory")
    batch.mkdir(mode=0o700)
    host, log = batch / "host.log", batch / "build.log"
    hashes = {"runner": digest(Path(__file__))}
    report = dict(diagnostic_ok=False, kernel_release=RELEASE, sha256=hashes)
    try:
        with TemporaryDirectory(prefix="ownership-l1-", dir=SANDBOX / "build") as tmp:
            inputs = (IMAGE, KERNEL / ".config", KERNEL / "vmlinux.symvers")
            hashes.update({p.name: digest(p) for p in inputs})
            if (KERNEL / "include/config/kernel.release").read_text().strip() != RELEASE:
                raise RuntimeError("unexpected L1 kernel release")
            with log.open("w") as stream:
                archive = build(Path(tmp), stream, hashes)
            args = ["qemu-system-x86_64", "-machine", "q35,accel=kvm,mem-merge=off",
                    "-cpu", "host", "-m", "512", "-smp", "2", "-kernel", str(IMAGE),
                    "-initrd", str(archive), "-append", "console=ttyS0 panic=-1",
                    "-nodefaults", "-no-reboot", "-display", "none", "-nic", "none",
                    "-serial", "stdio", "-monitor", "none"]
            report["qemu"] = args
            with host.open("wb") as stream:
                report["qemu_exit"] = subprocess.run(
                    args, stdin=subprocess.DEVNULL, stdout=stream,
                    stderr=subprocess.STDOUT, timeout=90).returncode
            inspect(host.read_text(errors="replace"), report)
            if any(digest(p) != hashes[p.name] for p in inputs):
                raise RuntimeError("L1 inputs changed during the test")
        report["diagnostic_ok"] = True
    finally:
        for path in (host, log):
            if path.exists():
                hashes[path.name] = digest(path)
        (batch / "summary.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
