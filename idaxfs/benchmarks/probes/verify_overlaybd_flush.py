#!/usr/bin/env python3
"""Check real ublk fsync/O_DSYNC delivery and data/index sync without a VM."""
import argparse
import hashlib
import json
import mmap
import os
from pathlib import Path
import re
import signal
import socket
import struct
import subprocess
import tempfile
import time


def call(path, **request):
    def exact(sock, size):
        out = bytearray()
        while len(out) < size:
            part = sock.recv(size - len(out))
            if not part:
                raise EOFError("short daemon response")
            out.extend(part)
        return out

    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(30)
        sock.connect(str(path))
        payload = json.dumps(request).encode()
        sock.sendall(struct.pack("!I", len(payload)) + payload)
        result = json.loads(exact(sock, struct.unpack("!I", exact(sock, 4))[0]))
    if result["status"] in ("error", "terminal_error", "invalid_request"):
        raise RuntimeError(result)
    return result


def block_state(device):
    root = Path("/sys/block") / device.name
    queue = {}
    for name in ("write_cache", "fua", "logical_block_size", "physical_block_size"):
        path = root / "queue" / name
        queue[name] = path.read_text().strip() if path.exists() else None
    return dict(queue=queue, stat=list(map(int, (root / "stat").read_text().split())))


def traces(directory):
    events = []
    pattern = re.compile(r"^(\d+\.\d+)\s+(fsync|fdatasync)\(\d+<([^>]+)>\)\s+=\s+(-?\d+)")
    for path in sorted(directory.glob("sync.trace.*")):
        for line in path.read_text().splitlines():
            match = pattern.match(line)
            if match:
                timestamp, operation, target, result = match.groups()
                events.append(dict(time=float(timestamp), operation=operation,
                                   path=target, result=int(result), trace=path.name))
    return sorted(events, key=lambda event: event["time"])


def read_pages(device, values):
    fd = os.open(device, os.O_RDONLY | os.O_DIRECT)
    try:
        with mmap.mmap(-1, 4096) as buffer:
            for index, value in enumerate(values):
                assert os.preadv(fd, [buffer], index * 4096) == 4096
                assert buffer[:] == bytes([value]) * 4096
    finally:
        os.close(fd)


def run(binary, name, fixture, root):
    work = root / name
    work.mkdir()
    raw = work / "base.raw"
    with raw.open("wb") as stream:
        stream.truncate(8 * 1024 * 1024)
    subprocess.run([str(fixture), "pack", str(raw), str(work / "packed")], check=True)
    config = work / "global.json"
    config.write_text(json.dumps(dict(ioEngine=0, registryFsVersion="v2", enableAudit=False,
        logPath=str(work / "overlaybd.log"),
        cacheConfig=dict(cacheType="file", cacheDir=str(work / "cache"), cacheSizeGB=1),
        download=dict(enable=False))))
    devices, phases = [], []
    with tempfile.TemporaryDirectory(prefix="p11-ublk-flush-") as sockets, (work / "daemon.log").open("w") as log:
        control = Path(sockets) / "control"
        process = subprocess.Popen(["strace", "-ff", "-ttt", "-T", "-yy",
            "-e", "trace=fsync,fdatasync", "-o", str(work / "sync.trace"), str(binary),
            "--socket-path", str(control), "--global-config", str(config),
            "--resize-global-config", str(config), "--metrics-listen-addr", "",
            "--log-level", "warn"], stdout=log, stderr=subprocess.STDOUT,
            start_new_session=True)
        try:
            deadline = time.monotonic() + 30
            while not control.exists():
                if process.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError((work / "daemon.log").read_text())
                time.sleep(.02)
            result = call(control, kind="create_overlaybd_runtime_device",
                source_image_config=str(work / "packed/image.json"), global_config=str(config),
                runtime_dir=str(work / "active"), read_only=False,
                runtime_upper_mode="logStructured", requested_virtual_size=None,
                known_source_virtual_size=raw.stat().st_size)
            devices.append(result["dev_id"])
            device = Path(result["device_path"])
            initial = block_state(device)
            (work / "initial.json").write_text(json.dumps(initial, indent=2) + "\n")
            expected_cache = "write back" if name == "durable" else "write through"
            assert initial["queue"]["write_cache"] == expected_cache, initial
            assert initial["queue"]["fua"] in (None, "0"), initial
            values = [41, 42, 43]
            for index, value in enumerate(values):
                dsync = index == len(values) - 1
                fd = os.open(device, os.O_RDWR | os.O_DIRECT | (os.O_DSYNC if dsync else 0))
                try:
                    with mmap.mmap(-1, 4096) as buffer:
                        buffer[:] = bytes([value]) * 4096
                        start = time.time()
                        assert os.pwrite(fd, buffer, index * 4096) == 4096
                        sync_errno = None
                        if not dsync:
                            try:
                                (os.fsync if index == 0 else os.fdatasync)(fd)
                            except OSError as error:
                                sync_errno = error.errno
                                if name == "durable":
                                    raise
                        end = time.time()
                finally:
                    os.close(fd)
                phases.append(dict(operation=("fsync", "fdatasync", "odsync")[index],
                                   offset=index * 4096, start=start, end=end,
                                   sync_errno=sync_errno))
            read_pages(device, values)
            final = block_state(device)
            call(control, kind="delete", dev_id=devices.pop())
            reopened = call(control, kind="create_overlaybd",
                image_config=str(work / "active/image.json"), global_config=str(config))
            devices.append(reopened["dev_id"])
            read_pages(Path(reopened["device_path"]), values)
        finally:
            for dev_id in devices:
                call(control, kind="delete", dev_id=dev_id)
            if control.exists() and process.poll() is None:
                call(control, kind="shutdown")
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=10)
    events = traces(work)
    for phase in phases:
        assert phase["sync_errno"] is None, phase
        phase["sync_events"] = [event for event in events if phase["start"] <= event["time"] <= phase["end"]]
        paths = {Path(event["path"]).name for event in phase["sync_events"] if event["result"] == 0}
        expected = {"upper.data", "upper.index"} if name == "durable" else set()
        assert paths == expected, phase
    result = dict(variant=name, binary=str(binary),
        binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
        affinity=sorted(os.sched_getaffinity(0)), initial=initial, final=final,
        phases=phases, readback="PASS", reopen_readback="PASS", result="PASS")
    (work / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--original", required=True, type=Path)
    parser.add_argument("--durable", required=True, type=Path)
    parser.add_argument("--fixture", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("run this isolated ublk verification with sudo")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    results = [run(binary.resolve(), name, args.fixture.resolve(), output)
               for name, binary in (("original", args.original), ("durable", args.durable))]
    (output / "summary.json").write_text(json.dumps(results, indent=2) + "\n")
    print(json.dumps({result["variant"]: result["result"] for result in results}))


if __name__ == "__main__":
    main()
