#!/usr/bin/env python3
"""Run real A9 KVM acceptance, retaining artifacts under runtime/runs/."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import threading
import time

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())
sys.path.insert(0, os.environ.get("IDAX_CONTROL_ROOT", str(ROOT / "linux/qemu")))
from bindings import BindingManager, CAPACITY
from qmp import QMP, QMPError
from host_checks import check as host_checks


def run(*args, **kwargs):
    return subprocess.run([str(a) for a in args], check=True, **kwargs)


def save(path, data):
    pending = path.with_suffix(".pending")
    pending.write_text(json.dumps(data, indent=2) + "\n")
    pending.replace(path)


def initrd(work, suite="A9", guest_init=None):
    root = work / "initramfs"
    for name in ("bin", "proc", "sys", "dev", "newroot"):
        (root / name).mkdir(parents=True, exist_ok=True)
    shutil.copy2("/usr/bin/busybox", root / "bin/busybox")
    for cmd in ("sh", "mount", "mkdir", "sleep", "switch_root", "poweroff"):
        (root / "bin" / cmd).symlink_to("busybox")
    (root / "init").write_text("""#!/bin/sh
export PATH=/bin
fail() { echo A9_GUEST_FAIL_INIT; poweroff -f; exit 1; }
mount -t devtmpfs devtmpfs /dev || fail
for n in 1 2 3 4 5; do [ -b /dev/vda ] && break; sleep 1; done
mount -t ext4 /dev/vda /newroot || fail
mkdir -p /newroot/host
mount -t 9p -o trans=virtio,version=9p2000.L,ro host /newroot/host || fail
exec switch_root /newroot /bin/bash /host/tests/guest/shared/guest_init.sh
""".replace("A9", suite))
    suites = dict(A9='shared', A10='private', A11='mmap', A12='checkpoint', A13='reclaim', A14='filesystem')
    selected = guest_init or f'tests/guest/{suites[suite]}/guest_init.sh'
    path = root / 'init'
    path.write_text(path.read_text().replace('/host/tests/guest/shared/guest_init.sh', f'/host/{selected}'))
    (root / "init").chmod(0o755)
    entries = ["."] + [str(p.relative_to(root)) for p in sorted(root.rglob("*"))]
    path = work / "initrd.cpio"
    with path.open("wb") as f:
        run("cpio", "-o", "-H", "newc", "--quiet", cwd=root,
            input=("\n".join(entries) + "\n").encode(), stdout=f)
    return path


def fixture(work, image_mib=32, bench_pages=0):
    tree = work / "tree"
    (tree / "dir").mkdir(parents=True)
    (tree / "dir/payload").write_bytes(b"A" * 4096 + b"B" * (7 * 4096))
    (tree / "dir").chmod(0o750)
    (tree / "dir/payload").chmod(0o640)
    os.link(tree / "dir/payload", tree / "hardlink")
    (tree / "link").symlink_to("dir/payload")
    with (tree / "sparse").open("wb") as f:
        f.write(b"S" * 4096)
        f.seek(15 * 4096)
        f.write(b"E" * 4096)
    if bench_pages:
        (tree / "bench").write_bytes(b"Q" * (bench_pages * 4096))
    image = work / "base.ext4"
    with image.open("wb") as f:
        f.truncate(image_mib << 20)
    run("mkfs.ext4", "-q", "-F", "-b", "4096", "-d", tree, image)
    run("e2fsck", "-fn", image, stdout=subprocess.DEVNULL)
    free = run("debugfs", "-R", f"testb {(image_mib << 20) // 4096 - 1}", image,
               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    assert "not in use" in free.stdout, free.stdout
    blocks = []
    for page in range(8):
        result = run("debugfs", "-R", f"bmap /dir/payload {page}", image,
                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        blocks.append(int(result.stdout.strip()))
    save(work / "fixture.json", {"blocks": blocks})
    run(ROOT / "target/debug/idax-shared-fixture", "create", work / "store-fixture", image,
        blocks[1], blocks[2], blocks[3], blocks[4], blocks[5])
    return json.loads((work / "store-fixture/view1.json").read_text())


class VM:
    def __init__(self, work, profile, ramdisk, peer=False, suite="A9", drives=(), kernel_append="", qemu_path=None, kernel_path=None, drive_cache="writeback", extra_args=(), idax_device=True, aperture_bytes=CAPACITY, root_snapshot=None):
        creation_started=time.perf_counter_ns()
        self.work = work
        self.suite = suite
        name = "peer" if peer else "main"
        self.log = work / f"{name}.log"
        self.lines = queue.Queue()
        self.seen = []
        root = work / f"{name}.qcow2"
        if root_snapshot:
            run('cp', '--reflink=auto', root_snapshot, root)
        else:
            run("qemu-img", "create", "-q", "-f", "qcow2", "-F", "raw", "-b",
                ROOT / "runtime/images/guest-root.ext4", root)
        root_ready=time.perf_counter_ns()
        self.socket = work / f"{name}.qmp"
        command = [str(qemu_path or ROOT / "build/qemu/qemu-system-x86_64"),
            "-machine", "q35,accel=kvm", "-cpu", "host", "-m", "1024", "-smp", "4",
            "-L", "/usr/share/qemu", "-bios", "/usr/share/seabios/bios-256k.bin",
            "-kernel", str(kernel_path or ROOT / f"build/kernel-{profile}/arch/x86/boot/bzImage"),
            "-initrd", str(ramdisk), "-append",
            f"console=ttyS0 panic=-1 nokaslr quiet idax.run={work.relative_to(ROOT)}" +
            (" loglevel=7" if profile != "basic" else "") +
            (" idax.peer=1" if peer else "") + (" " + kernel_append if kernel_append else ""),
            "-nographic", "-no-reboot", "-nodefaults", "-serial", "stdio", "-monitor", "none",
            "-qmp", f"unix:{self.socket},server=on,wait=off", "-S",
            "-trace", f"enable=kvm_set_user_memory,file={work / (name + '-kvm.log')}",
            "-drive", f"file={root},format=qcow2,if=virtio,node-name=rootdisk",
            "-fsdev", f"local,id=host,path={ROOT},security_model=none,readonly=on",
            "-device", "virtio-9p-pci,fsdev=host,mount_tag=host"]
        if idax_device:
            command += ["-device", "incremental-dax" +
                        (f',aperture-size={aperture_bytes}' if aperture_bytes != CAPACITY else '')]
            if aperture_bytes > CAPACITY:
                command += ['-global', f'q35-pcihost.pci-hole64-size={2 * aperture_bytes}']
        for index, drive in enumerate(drives):
            command += ["-drive", f"file={drive},format=raw,if=virtio,cache={drive_cache},node-name=upper{index}"]
        command.extend(extra_args)
        self.process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        text=True, bufsize=1)
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        spawned=time.perf_counter_ns()
        start = time.monotonic()
        while not self.socket.exists():
            if self.process.poll() is not None or time.monotonic() - start > 15:
                raise RuntimeError(f"QEMU failed: {self.log.read_text()}")
            time.sleep(0.05)
        socket_ready=time.perf_counter_ns()
        self.qmp = QMP(self.socket)
        self.qmp.idax_capacity = aperture_bytes
        self.manager = BindingManager(self.qmp) if idax_device else None
        self.creation_profile=dict(root_ns=root_ready-creation_started,spawn_ns=spawned-root_ready,
            socket_ns=socket_ready-spawned,qmp_ns=time.perf_counter_ns()-socket_ready,
            total_ns=time.perf_counter_ns()-creation_started)

    def _read(self):
        with self.log.open("w") as f:
            for line in self.process.stdout:
                f.write(line)
                f.flush()
                self.lines.put(line)
        self.lines.put(None)

    def wait(self, marker, timeout=180):
        start = time.monotonic()
        while True:
            if time.monotonic() - start > timeout:
                raise TimeoutError(f"waiting for {marker}: {self.log}")
            try:
                line = self.lines.get(timeout=1)
            except queue.Empty:
                continue
            if line is None or f"{self.suite}_GUEST_FAIL" in line:
                raise RuntimeError(f"guest failed waiting for {marker}: {self.log.read_text()[-10000:]}")
            self.seen.append(line)
            if f"{self.suite}_" in line:
                print(line.strip(), flush=True)
            if marker in line:
                return

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.reader.join(timeout=5)
        if hasattr(self, 'qmp'):
            self.qmp.close()


def rejected(action, exception):
    try:
        action()
    except exception:
        return
    raise AssertionError("invalid operation succeeded")


def resident_maps(vm):
    records = []
    current = None
    for line in Path(f"/proc/{vm.process.pid}/smaps").read_text().splitlines():
        if re.match(r"^[0-9a-f]+-", line):
            current = None
            if "/store-fixture/store/" in line:
                current = {"mapping": line}
                records.append(current)
        elif current is not None and line.split(":")[0] in (
                "Rss", "Pss", "Shared_Clean", "Private_Clean", "Locked"):
            key, value = line.split(":")
            current[key] = int(value.split()[0])
    return records


def main():
    started = time.monotonic()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", default="basic", choices=("basic", "kasan", "kcsan"))
    parser.add_argument("--single-vm", action="store_true")
    parser.add_argument("--pressure", action="store_true", help="use sudo for an isolated memory cgroup")
    parser.add_argument("--validation-dir", type=Path,
                        default=ROOT / "results/guest-shared",
                        help="destination for successful run artifacts")
    args = parser.parse_args()
    work = ROOT / "runtime/runs" / f"a9-{args.profile}-{time.time_ns()}"
    work.mkdir(parents=True)
    print(f"A9 artifacts: {work}", flush=True)
    with (ROOT / "runtime/images/rootfs.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        phase = time.monotonic()
        manifest = fixture(work)
        costs = {"fixture_and_export_seconds": time.monotonic() - phase}
        ramdisk = initrd(work)
        main_vm = peer_vm = None
        group = None
        try:
            main_vm = VM(work, args.profile, ramdisk)
            phase = time.monotonic()
            table = main_vm.manager.publish(manifest)
            costs["initial_bind_seconds"] = time.monotonic() - phase
            save(work / "table1.json", table)
            before = main_vm.qmp.execute("x-query-idax")
            save(work / "bindings-before.json", before)
            host_checks(main_vm.qmp, manifest, work)
            for e in manifest["extents"]:
                rejected(lambda: main_vm.manager.bind(manifest, e, e["file_offset"], e["length"] + 4096), ValueError)
            if not args.single_vm:
                peer_vm = VM(work, args.profile, ramdisk, peer=True)
                peer_table = peer_vm.manager.publish(manifest)
                assert peer_table == table
            if args.pressure:
                group = f"idax-a9-{os.getpid()}"
                pids = [str(vm.process.pid) for vm in (main_vm, peer_vm) if vm]
                run("sudo", "-n", sys.executable, ROOT / "tests/guest/shared/pressure.py", "setup", group, *pids)
                # Discard untouched preparation cache before the VMs' first read,
                # so new file-cache charges belong to the isolated group.
                for path in {e["path"] for e in manifest["extents"]}:
                    with open(path, "rb") as f:
                        os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            main_vm.qmp.execute("cont")
            if peer_vm:
                peer_vm.qmp.execute("cont")
                peer_vm.wait("A9_PEER_READY")
            main_vm.wait("A9_LIVE_READY")
            # Device-owned fd/leases outlive the monitor connection.
            main_vm.qmp.close()
            main_vm.qmp = QMP(main_vm.socket)
            main_vm.manager = BindingManager(main_vm.qmp)
            kvm_before = (work / "main-kvm.log").read_text()
            slots = re.findall(r"Slot#(\d+) flags=0x2 gpa=(0x[0-9a-f]+) size=" +
                               hex(CAPACITY) + r" .*ret=0", kvm_before)
            assert slots, "missing read-only KVM aperture registration"
            for b in main_vm.manager.bindings:
                rejected(lambda: main_vm.manager.unbind(b), QMPError)
            maps = {"main": resident_maps(main_vm)}
            if peer_vm:
                maps["peer"] = resident_maps(peer_vm)
                assert sum(m.get("Shared_Clean", 0) for m in maps["main"]) > 0, maps
                assert sum(m.get("Shared_Clean", 0) for m in maps["peer"]) > 0, maps
            assert all(m.get("Locked", 0) == 0 for group in maps.values() for m in group)
            save(work / "host-residency.json", maps)
            if group:
                pressure = run("sudo", "-n", sys.executable, ROOT / "tests/guest/shared/pressure.py", "stress", group,
                               stdout=subprocess.PIPE, text=True, timeout=45)
                save(work / "pressure.json", json.loads(pressure.stdout))
                reclaimed = {"main": resident_maps(main_vm), "peer": resident_maps(peer_vm) if peer_vm else []}
                save(work / "host-reclaimed.json", reclaimed)
                assert sum(m.get("Rss", 0) for m in reclaimed["main"]) < sum(
                    m.get("Rss", 0) for m in maps["main"]), (maps, reclaimed)
                print("A9_NATURAL_RECLAIM_PASS", flush=True)
            phase = time.monotonic()
            run(ROOT / "target/debug/idax-shared-fixture", "append", work / "store-fixture")
            costs["late_seal_and_export_seconds"] = time.monotonic() - phase
            manifest2 = json.loads((work / "store-fixture/view2.json").read_text())
            phase = time.monotonic()
            table2 = main_vm.manager.publish(manifest2)
            costs["late_bind_seconds"] = time.monotonic() - phase
            after = main_vm.qmp.execute("x-query-idax")
            for old in before:
                current = next(b for b in after if b["index"] == old["index"])
                assert {k: v for k, v in current.items() if k != "refs"} == {
                    k: v for k, v in old.items() if k != "refs"}
            assert len(after) == len(before) + 1
            save(work / "bindings-after.json", after)
            files = []
            for path in sorted({e["path"] for e in manifest["extents"] + manifest2["extents"]}):
                st = Path(path).stat()
                files.append({"path": path, "device": st.st_dev, "inode": st.st_ino,
                              "length": st.st_size, "allocated_bytes": st.st_blocks * 512})
            save(work / "backing-files.json", files)
            assert (work / "main-kvm.log").read_text() == kvm_before, "late bind changed KVM slots"
            save(work / "table2.json", table2)
            main_vm.wait("A9_DRAINED")
            save(work / "host-refaulted.json", {"main": resident_maps(main_vm),
                 "peer": resident_maps(peer_vm) if peer_vm else []})
            assert all(b["refs"] == 0 for b in main_vm.qmp.execute("x-query-idax"))
            # Forget saved roots: the VMM's transferred lease must still retain data.
            # Only source objects already converted to full composite pages may
            # be collected; every exported object must retain its QEMU lease.
            result = run(ROOT / "target/debug/idax-shared-fixture", "gc", work / "store-fixture",
                         stdout=subprocess.PIPE, text=True)
            for e in manifest2["extents"]:
                assert Path(e["path"]).exists(), result.stdout
            for b in list(main_vm.manager.bindings):
                main_vm.manager.unbind(b)
                main_vm.manager.unbind(b)  # idempotent acknowledgement retry
            assert main_vm.qmp.execute("x-query-idax") == []
            # Drained addresses may be reused only with a fresh generation.
            main_vm.qmp.close()
            main_vm.qmp = QMP(main_vm.socket)
            main_vm.manager = BindingManager(main_vm.qmp)
            rebound, _ = main_vm.manager.bind(manifest, manifest["extents"][0])
            assert rebound["generation"] > before[0]["generation"]
            rejected(lambda: main_vm.manager.unbind(before[0]), QMPError)
            main_vm.manager.unbind(rebound)
            if peer_vm:
                save(work / "peer-check.json", {})
                peer_vm.wait("A9_PEER_SURVIVED_UNBIND")
                save(work / "peer-release.json", {})
                peer_vm.wait("A9_GUEST_PASS")
                peer_vm.process.wait(timeout=20)
            save(work / "unbind-done.json", {})
            main_vm.wait("A9_GUEST_PASS")
            main_vm.process.wait(timeout=20)
            for vm in (main_vm, peer_vm):
                if vm:
                    assert vm.process.returncode == 0
                    text = vm.log.read_text()
                    assert not re.search(r"WARNING:|BUG:|KASAN:|KCSAN:|Oops:|possible circular", text)
            result = run(ROOT / "target/debug/idax-shared-fixture", "gc", work / "store-fixture",
                         stdout=subprocess.PIPE, text=True)
            assert "collected=[]" not in result.stdout
            costs["end_to_end_seconds"] = time.monotonic() - started
            seal_costs = [json.loads((work / f"store-fixture/view{n}-costs.json").read_text()) for n in (1, 2)]
            assert all(c["upper_data_bytes"] == 4096 and c["private_pages_before"] == 1 and
                       c["private_pages_after"] == 0 and c["seal_body_copy_bytes"] == 0 and
                       c["published_index_bytes"] > 0 for c in seal_costs)
            save(work / "summary.json", {"profile": args.profile, "result": "PASS",
                 "vms": 1 if args.single_vm else 2, "initial_bindings": len(before),
                 "final_bindings": len(after), "capacity_bytes": CAPACITY,
                 "late_bind_bytes": sum(b["length"] for b in after) - sum(b["length"] for b in before),
                 "kvm_aperture_slots": sorted(set(slot for slot, _ in slots)),
                 "live_file_vmas_before": len(maps["main"]),
                 "aperture_pages": CAPACITY // 4096,
                 "page_descriptor_bytes": json.loads(next(line.split('A9_SURVIVING ', 1)[1]
                     for line in reversed(main_vm.seen) if 'A9_SURVIVING ' in line))['page_metadata_bytes'],
                 "dax_address_holes_after": CAPACITY - sum(b["length"] for b in after),
                 "costs": costs,
                 "seal_costs": seal_costs,
                 "collected": result.stdout.strip()})
            output = args.validation_dir
            output.mkdir(parents=True, exist_ok=True)
            for name in ("main.log", "peer.log", "host-residency.json", "bindings-before.json",
                         "bindings-after.json", "summary.json", "pressure.json", "host-reclaimed.json",
                         "main-kvm.log", "peer-kvm.log", "host-refaulted.json", "backing-files.json"):
                if (work / name).exists():
                    shutil.copy2(work / name, output / f"{args.profile}-{name}")
            print(f"A9_HOST_PASS profile={args.profile} artifacts={work}", flush=True)
        finally:
            if peer_vm:
                peer_vm.close()
            if main_vm:
                main_vm.close()
            if group:
                run("sudo", "-n", sys.executable, ROOT / "tests/guest/shared/pressure.py", "cleanup", group)


if __name__ == "__main__":
    main()
