#!/usr/bin/env python3
"""Two real Firecracker VMs: every mmap PTE and host PFN, then write isolation.

Run with sudo. Disables KSM for the experiment and restores its prior setting.
No hash validation and no guest anonymous-buffer PFNs masquerading as sharing.
"""
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from control import Guest, command


def run(*args):
    return subprocess.run(args, check=True, capture_output=True, text=True)


def host_pfn(pid, address):
    with open(f"/proc/{pid}/pagemap", "rb", buffering=0) as stream:
        stream.seek(address // 4096 * 8)
        entry, = struct.unpack("Q", stream.read(8))
    assert entry >> 63, f"host PTE absent: {address:#x}"
    pfn = entry & ((1 << 55) - 1)
    assert pfn, "host pagemap PFNs unavailable"
    return pfn


def main():
    assert os.geteuid() == 0, "run with sudo"
    directory = ROOT / "results/runs" / ("shared_mapping-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime()))
    directory.mkdir(parents=True)
    # Short Unix paths; this directory is still underneath IDAX_sandbox.
    link = Path(f"/tmp/idax-shared_mapping-{os.getpid()}")
    link.symlink_to(directory, target_is_directory=True)
    ksm = Path("/sys/kernel/mm/ksm/run")
    prior_ksm = ksm.read_text() if ksm.exists() else None
    processes, streams, guests = [], [], []
    report = {"phase":"shared_mapping", "passed":False, "run":str(directory.relative_to(ROOT)), "ksm":0}
    try:
        if prior_ksm is not None:
            ksm.write_text("0\n")
        payload = b"".join(bytes([1 + n % 251]) * 4096 for n in range(256))
        source = directory / "source.raw"
        source.write_bytes(payload)
        source.chmod(0o444)
        base = directory / "root.ext4"
        run("cp", "--reflink=auto", str(ROOT / "build/integrated/smoke-root.ext4"), str(base))
        run("debugfs", "-w", "-R", f"write {source} /probe.bin", str(base))
        observations = []
        for n in range(2):
            disk = directory / f"root-{n}.ext4"
            run("cp", "--reflink=auto", str(base), str(disk))
            config = {
                "boot-source":{"kernel_image_path":str(ROOT / "build/integrated/kernel/vmlinux"),
                    "boot_args":"console=ttyS0 reboot=k panic=1 pci=off mitigations=off init=/init damon_reclaim.enabled=N"},
                "drives":[{"drive_id":"tools","path_on_host":str(ROOT / "build/integrated/tools.ext4"),"is_root_device":True,"is_read_only":True},
                          {"drive_id":"user","path_on_host":str(disk),"is_root_device":False,"is_read_only":False}],
                "machine-config":{"vcpu_count":2,"mem_size_mib":512,"track_dirty_pages":True},
                "vsock":{"guest_cid":3+n,"uds_path":str(link / f"vsock-{n}")},
                "balloon":{"amount_mib":0,"deflate_on_oom":True,"free_page_reporting":True},
            }
            config_path = directory / f"config-{n}.json"
            config_path.write_text(json.dumps(config))
            log = open(directory / f"serial-{n}.log", "wb")
            streams.append(log)
            device = link / f"idax-{n}"
            process = subprocess.Popen([str(ROOT / "build/integrated/firecracker-target/x86_64-unknown-linux-musl/release/firecracker"),
                "--api-sock",str(link / f"api-{n}"),"--config-file",str(config_path)],
                env=dict(os.environ, IDAX_CONTROL_SOCKET=str(device)),stdout=log,stderr=subprocess.STDOUT)
            processes.append(process)
            deadline = time.monotonic() + 60
            while True:
                if process.poll() is not None:
                    raise RuntimeError(f"VM {n} exited {process.returncode}; see serial-{n}.log")
                try:
                    guest = Guest(link / f"vsock-{n}")
                    guest.call("status")
                    break
                except (OSError, RuntimeError, ValueError):
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"VM {n} helper not ready")
                    time.sleep(.1)
            guests.append(guest)
            with open(source, "rb") as source_file:
                command(device, {"op":"bind","index":0,"generation":1,"offset":0,"length":len(payload),"file_offset":0},source_file.fileno())
            tx = f"shared_mapping-{n}"
            guest.call("freeze",tx=tx)
            guest.call("install",tx=tx,path="/probe.bin",extents=[dict(logical=0,offset=0,length=len(payload),binding=0,generation=1)])
            guest.call("thaw",tx=tx,consistent=True)
            view = guest.call("mmap",path="/probe.bin")
            state = command(device,{"op":"query"})
            assert view["sum"] == sum(payload), "guest mmap bytes differ"
            assert len(view["pages"]) == 256
            for page in view["pages"]:
                assert page["head"] == list(payload[page["offset"]:page["offset"]+16]), "nonzero pattern differs"
                offset = page["gpa"] - state["state"]["aperture"]
                assert 0 <= offset < state["state"]["capacity"], "file PTE points at ordinary guest RAM"
                hva = state["hva"] + offset
                # Resolve compact-window GPA back to the exact source file offset.
                source_offset = offset
                if offset >= state["state"]["capacity"] - (1 << 30):
                    matches = [w for w in state["state"]["windows"].values() if w["offset"] <= offset < w["offset"] + w["length"]]
                    assert len(matches) == 1
                    source_offset = matches[0]["source"] + offset - matches[0]["offset"]
                assert source_offset == page["offset"], "GPA resolves to wrong source offset"
                page.update(hva=hva, host_pfn=host_pfn(process.pid,hva), source_offset=source_offset)
            observations.append(view)
            report.setdefault("vms",[]).append({"pid":process.pid,"source_hints":state["source_hints"],"memslots":state["memslots"]})
            (directory / f"mapping-{n}.json").write_text(json.dumps(view,indent=2)+"\n")
        assert [p["host_pfn"] for p in observations[0]["pages"]] == [p["host_pfn"] for p in observations[1]["pages"]]
        guests[0].call("write",path="/probe.bin",offset=0,data="IDAX-private-write")
        changed = guests[0].call("mmap",path="/probe.bin")
        unchanged = guests[1].call("mmap",path="/probe.bin")
        assert changed["pages"][0]["head"] == list(b"IDAX-private-wri")
        assert unchanged["sum"] == sum(payload) and source.read_bytes() == payload
        report.update(shared_pages=256,shared_bytes=len(payload),write_isolation=True,core_shared_path_passed=True,
                      passed=all(v["source_hints"] for v in report["vms"]))
        if not report["passed"]:
            report["missing"]="Host KVM_IDAX_SOURCE is absent; source registry/prefault acceptance still required on patched host"
    except Exception as exc:
        report["error"] = str(exc)
        raise
    finally:
        for guest in guests:
            guest.close()
        for process in processes:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        for stream in streams:
            stream.close()
        if prior_ksm is not None:
            ksm.write_text(prior_ksm)
        link.unlink(missing_ok=True)
        report["cleanup"]={"created_vmm_alive":any(p.poll() is None for p in processes),"ksm_restored":prior_ksm is None or ksm.read_text()==prior_ksm}
        (directory / "result.json").write_text(json.dumps(report,indent=2)+"\n")
        (ROOT / "results/shared_mapping.json").write_text(json.dumps(report,indent=2)+"\n")
        print(json.dumps(report,indent=2))


if __name__ == "__main__":
    main()
