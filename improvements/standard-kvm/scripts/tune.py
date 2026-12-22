"""Small component checks first. Full held-mapping gate before any paired costs."""
import sys
from pathlib import Path

from . import parity as p
from .verify import diag, common

COMPONENTS = ("local", "keyboard", "publish", "base")


def inspect(cell, name, lock):
    folder = cell / "files/gate"
    result = p.load(folder / "result.json")
    common(folder, result, lock, "off")
    p.after.readback(cell, folder, lock)
    check = p.check
    obs = diag.gate(folder, result)
    check(obs["shared"] == 1024 and obs["file_read_B"] == 0, "gate: lost DAX")
    daemon = result["evidence"]["services"]["uvm-ublk-daemon"]
    check(daemon["ram_io_engine"] == 0 and daemon["root_io_engine"] == 2, "root or RAM mode")
    saves = [e["timing"] for e in result["events"] if e["kind"] == "SNAPSHOT"]
    if name == "publish":
        check(any(t["ram_reused_bytes"] for t in saves), "no overlapping RAM verification")
    cold = result["lifecycle"][0]
    return dict(arm=name, build=lock["build"], shared=obs["shared"],
                request_ns=cold["start_request_ns"], prepare_ns=cold["start_prepare_ns"],
                uname_ns=cold["start_phases_ns"]["uname"], mkdir_ns=cold["start_phases_ns"]["mkdir"],
                reused_B=sum(t["ram_reused_bytes"] for t in saves),
                rehash_B=sum(t["ram_rehash_bytes"] for t in saves))


def component(root, baseline, name):
    p.check(name in COMPONENTS, "unexpected component")
    def freeze():
        return p.after.candidate(p.after.stock(root, baseline), name + "-buffered")
    lock = freeze()
    cell = p.prepare(root, name, name, lock)
    (cell / "lock.json").write_bytes(p.run.canonical(lock))
    p.stage(root, cell, "gate", "file-io", "gate", "C", "gate")
    row = inspect(cell, name, lock)
    p.release(cell, name)
    p.check(lock == freeze(), "component drift")
    (cell / "component.json").write_bytes(p.run.canonical(row))
    print(row, flush=True)


if __name__ == "__main__":
    for part in sys.argv[3:]:
        component(Path(sys.argv[1]), Path(sys.argv[2]), part)
