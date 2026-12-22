"""Standalone KVM feature probe, run outside VMM tracing and timing."""
import errno
import fcntl
import json
import os
from pathlib import Path
import struct
import sys


def probe(expect):
    ept = Path("/sys/module/kvm_intel/parameters/ept").read_text().strip()
    kvm = os.open("/dev/kvm", os.O_RDWR)
    vm = fcntl.ioctl(kvm, 0xAE01, 0)
    try:
        result = dict(kernel=os.uname().release, boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                      api=fcntl.ioctl(kvm, 0xAE00), readonly=fcntl.ioctl(kvm, 0xAE03, 81),
                      prefault=fcntl.ioctl(kvm, 0xAE03, 236), ept=ept, ublk=Path("/dev/ublk-control").exists(),
                      controllers=Path("/sys/fs/cgroup/cgroup.controllers").read_text().split())
        try:
            fcntl.ioctl(vm, 0x4028AEE1, bytearray(struct.pack("5Q", 0, 0, 0, 0, 5)))
            result["probe_errno"] = 0
        except OSError as exc:
            result["probe_errno"] = exc.errno
        print(json.dumps(result), flush=True)
        if (result["api"] != 12 or ept != "Y" or not all(result[k] for k in ("readonly", "prefault", "ublk"))
                or not {"memory", "cpu", "io"} <= set(result["controllers"])
                or result["probe_errno"] != {"stock": errno.ENOTTY, "patched": 0}[expect]):
            raise ValueError("unsupported capability or unexpected source probe")
    finally:
        os.close(vm)
        os.close(kvm)


if __name__ == "__main__":
    probe(sys.argv[1])
