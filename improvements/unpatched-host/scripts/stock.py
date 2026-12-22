"""Build a minimal disposable Linux L1 root and boot it with an independently built bzImage."""
from pathlib import Path
import argparse
import os
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory

from evaluation.setup.host_build import BUILD, ROOT, manifest
from evaluation.workloads.runner.backends import FAST_BUILD, FAST_MODES

REPO = ROOT.parent
STAGE = Path(__file__).resolve().parent
MODES = ("read", "mmap", "both", "restore-read", "restore-mmap", "restore-both",
         *("fast-" + mode for mode in FAST_MODES))


def copy(src, path):
    path.parent.mkdir(exist_ok=True, parents=True)
    if src.is_dir():
        shutil.copytree(src, path, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
    else:
        shutil.copy2(src, path)
        path.chmod(path.stat().st_mode & 0o777)


def populate(root, fixture, candidate=None):
    for d in ("dev", "run", "tmp", "sys", "proc", "root", "out", "etc/overlaybd", "var/log",
              "var/tmp", "usr/bin", "usr/sbin", "usr/lib", "lab/IDAX_sandbox/runtime"):
        (root / d).mkdir(parents=True, exist_ok=True)
    for d in ("bin", "sbin", "lib"):
        (root / d).symlink_to("usr/" + d)
    (root / "tmp").chmod(0o1777)
    for f, data in {
        "etc/passwd": "root:x:0:0:root:/root:/bin/bash\nnobody:x:65534:65534:nobody:/:/bin/false",
        "etc/group": "root:x:0:\nnogroup:x:65534:",
        "etc/hosts": "127.0.0.1 localhost stock",
        "etc/nsswitch.conf": "hosts: files\npasswd: files\ngroup: files",
        "etc/overlaybd/overlaybd.json": "{}",
        "lab/IDAX_sandbox/runtime/regctl.json": '{"hosts":{"localhost:15000":{"tls":"disabled"}}}',
    }.items():
        (root / f).write_text(data + "\n")
    names = ("bash busybox sudo apt-get dpkg-query debugfs mkfs.ext4 resize2fs sysctl modprobe getent python3.12 ip tc env findmnt mount cp mv rm ln ls ps mkdir cat chmod grep "
             "xtables-legacy-multi umoci tar gzip zstd curl jq strace readlink stat head tail awk sed "
             "basename dirname touch date truncate find cut wc du df sort xargs sha256sum sync uname")
    binaries = [Path(shutil.which(n, path="/usr/sbin:/usr/bin")) for n in names.split()]
    for binary in binaries:
        copy(binary, root / binary.relative_to("/"))
    for n, target in {"bin/sh": "bash", "bin/python3": "python3.12", "bin/zcat": "busybox",
                      **{"sbin/" + n: "xtables-legacy-multi" for n in
                         ("iptables", "iptables-restore", "iptables-save", "ip6tables", "ip6tables-restore")}}.items():
        (root / n).symlink_to(target)
    for source in ("etc/os-release", "etc/mke2fs.conf", "etc/ssl/certs/ca-certificates.crt", "usr/share/ca-certificates"):
        copy(Path("/") / source, root / source)
    db = root / "var/lib/dpkg"
    db.mkdir(parents=True)
    (db / "status").write_bytes(subprocess.check_output(["dpkg-query", "-s", "ca-certificates"]))
    for d in ("/usr/lib/python3.12", "/usr/lib/x86_64-linux-gnu/xtables"):
        copy(Path(d), root / d[1:])
    if candidate is not None:
        if candidate not in MODES:
            raise ValueError("expected a frozen standard KVM candidate")
        (root / "candidate").write_text(candidate + "\n")
    variant = "standard-kvm-restore" if candidate and candidate.startswith("restore-") else "standard-kvm"
    if candidate and candidate.startswith("fast-"):
        variant = FAST_BUILD
    build = (ROOT / "build" / variant if candidate else BUILD) / "integrated"
    m = manifest.load_manifest(build / "build-manifest.json", "integrated", verify=True)
    binaries.extend(build / row["path"] for k, row in m["artifacts"].items() if k not in ("tools", "kernel"))
    binaries.extend(Path("/usr/lib/python3.12/lib-dynload").glob("*.so"))
    binaries.extend(Path("/usr/lib/x86_64-linux-gnu/xtables").glob("*.so"))
    numpy = Path("/usr/lib/python3/dist-packages/numpy")
    copy(numpy, root / numpy.relative_to("/"))
    binaries.extend(numpy.rglob("*.so"))
    libraries = subprocess.run(["ldd", *binaries], text=True, capture_output=True, env=dict(os.environ, LC_ALL="C"))
    for name in set(re.findall(r"(?:=>\s+|^\s*)(/\S+)\s+\(0x", libraries.stdout, re.M)):
        copy(Path(name), root / name[1:])
    probes = () if candidate else ("IDAX_sandbox/build/opt19-next/probe/ownership.ko",
                                   "IDAX_sandbox/build/opt19-next/file_rq/file_rq.ko")
    for p in ("IDAX_sandbox/config/sources.lock.json", "IDAX_sandbox/config/tools-version",
              "IDAX_sandbox/scripts/lab-guest.py", *probes, "evaluation/workloads/tasks",
              "evaluation/workloads/graphs", "evaluation/run.sh", "evaluation/file_io/fixture.c"):
        copy(REPO / p, root / "lab" / p)
    for d in ("IDAX_sandbox/scripts", "evaluation/setup", "evaluation/checkpoint", "evaluation/workloads",
              "evaluation/file_io", "evaluation/AgentSandboxBench/scripts"):
        for src in (REPO / d).rglob("*.py"):
            if "tests" not in src.parts and ".artifacts" not in src.parts:
                copy(src, root / "lab" / src.relative_to(REPO))
    for n in ("stock-init.sh", "stock-run.sh", "trace.py", "capabilities.py"):
        copy(STAGE / n, root / "lab" / STAGE.relative_to(REPO) / n)
    copy(build, root / "lab" / build.relative_to(REPO))
    copy(fixture, root / "fixture")
    copy(STAGE / "stock-init.sh", root / "init")
    (root / "init").chmod(0o755)


def launch(dest, kernel, fixture, probe, candidate=None):
    dest.mkdir(mode=0o700)
    with TemporaryDirectory(dir=BUILD) as work:
        root = Path(work) / "root"
        populate(root, fixture, candidate)
        disk = Path(work) / "root.ext4"
        subprocess.run(["mkfs.ext4", "-q", "-F", "-d", root, disk, "64G"], check=True)
        args = ["qemu-system-x86_64", "-machine", "q35,accel=kvm,mem-merge=off", "-cpu", "host",
                "-m", "32768", "-smp", "16", "-kernel", kernel,
                "-append", "root=/dev/vda rw init=/init console=ttyS0 panic=-1 quiet" + (" probe-only" if probe else ""),
                "-nographic", "-no-reboot", "-nodefaults", "-serial", "stdio", "-monitor", "none",
                "-drive", f"file={disk},format=raw,if=virtio,cache=none",
                "-fsdev", f"local,id=out,path={dest},security_model=none",
                "-device", "virtio-9p-pci,fsdev=out,mount_tag=out", "-netdev", "user,id=lab",
                "-device", "virtio-net-pci,netdev=lab"]
        with (dest / "serial.log").open("xb") as log:
            subprocess.run(args, timeout=120 if probe else 1800, check=True, stdout=log, stderr=subprocess.STDOUT)
        if not (dest / "probe.json").is_file() or (not probe and (dest / "exit").read_text().strip() != "0"):
            raise RuntimeError("L1 failed, see private serial log")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("kernel", type=Path)
    parser.add_argument("fixture", type=Path)
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--standard-kvm", choices=MODES)
    a = parser.parse_args()
    launch(a.directory.resolve(), a.kernel.resolve(), a.fixture.resolve(), a.probe, a.standard_kvm)
