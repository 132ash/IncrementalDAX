#!/usr/bin/env python3
"""One KVM guest, two independent writable views and a plain ext4 reference."""
import argparse
import fcntl
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())
sys.path.insert(0, str(ROOT / "tests/guest/shared"))
from run import VM, fixture, initrd, run, save


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=("basic", "kasan", "kcsan"), default="basic")
    parser.add_argument("--validation-dir", type=Path, default=ROOT / "results/guest-private")
    args = parser.parse_args()
    args.validation_dir.mkdir(parents=True, exist_ok=True)
    (args.validation_dir / f"{args.profile}-summary.json").unlink(missing_ok=True)
    started = time.monotonic()
    work = ROOT / "runtime/runs" / f"a10-{args.profile}-{time.time_ns()}"
    work.mkdir(parents=True)
    print(f"A10 artifacts: {work}", flush=True)
    with (ROOT / "runtime/images/rootfs.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        manifest = fixture(work)
        immutable = {e["path"]: Path(e["path"]).read_bytes() for e in manifest["extents"]}
        reference = work / "reference.ext4"
        # This full image is only the test oracle, never an idax backing.
        with reference.open("wb") as out:
            out.truncate(manifest["length"])
            for e in manifest["extents"]:
                out.seek(e["logical"])
                out.write(immutable[e["path"]][e["file_offset"]:e["file_offset"] + e["length"]])
        drives = [work / "upper-a.data", work / "upper-b.data", reference,
                  work / "upper-small.data", work / "upper-error.data"]
        for path, length in zip(drives, (32 << 20, 32 << 20, 0, 4096, 64 << 10)):
            if length:
                with path.open("xb") as f:
                    f.truncate(length)  # sparse capacity, not a copy of lower
        vm = None
        try:
            vm = VM(work, args.profile, initrd(work, "A10"), suite="A10", drives=drives)
            table = vm.manager.publish(manifest)
            save(work / "table1.json", table)
            bindings = vm.qmp.execute("x-query-idax")
            vm.qmp.execute("cont")
            vm.wait("A10_FIRST_WRITE")
            first = json.loads(next(line.split("A10_FIRST_WRITE ", 1)[1]
                                    for line in vm.seen if "A10_FIRST_WRITE " in line))
            with drives[0].open("rb") as f:
                f.seek(first["upper_offset"])
                page = f.read(4096)
            expected = bytearray(b"C" * 4096)
            expected[37:68] = b"p" * 31
            assert page == expected, "fsync did not reach the actual host upper file"
            save(work / "host-checked.json", {})
            vm.wait("A10_GUEST_PASS")
            vm.process.wait(timeout=30)
            vm.reader.join(timeout=5)
            assert vm.process.returncode == 0
            log = vm.log.read_text()
            assert not re.search(r"WARNING:|BUG:|KASAN:|KCSAN:|Oops:|possible circular|blocked for more than", log)
            for path, before in immutable.items():
                assert Path(path).read_bytes() == before, f"shared object changed: {path}"
            run("e2fsck", "-fn", reference, stdout=subprocess.DEVNULL)
            reports = [json.loads(line.split("A10_REPORT ", 1)[1])
                       for line in log.splitlines() if "A10_REPORT " in line]
            assert len(reports) == 1
            costs = [{"file": p.name, "length": p.stat().st_size,
                      "allocated_bytes": p.stat().st_blocks * 512} for p in drives]
            save(work / "summary.json", {"result": "PASS", "profile": args.profile,
                 "seconds": time.monotonic() - started, "first_write": first,
                 "guest": reports[0], "backing_files": costs,
                 "immutable_objects_unchanged": len(immutable), "bindings": bindings})
            print(f"A10_HOST_PASS profile={args.profile}", flush=True)
        finally:
            if vm:
                vm.close()
            args.validation_dir.mkdir(parents=True, exist_ok=True)
            # Keep failing serial output as well as successful output.
            for name in ("main.log", "main-kvm.log", "summary.json"):
                if (work / name).exists():
                    shutil.copy2(work / name, args.validation_dir / f"{args.profile}-{name}")


if __name__ == "__main__":
    main()
