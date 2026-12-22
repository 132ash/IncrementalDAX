"""Install the ZERO-aware VMM and its paired server on the swift guest."""
from pathlib import Path
import shutil

from . import holes_build as vmm, holes_server as server, sparse_build
from .next_build import ROOT, manifest

SWIFT = "f82ed8be6d81c02df176a4582cd5dcc61e161038d24ea54401f89a3d016a8cc5"


def sources():
    path = ROOT / "build/standard-kvm-swift/integrated"
    base = manifest.load_manifest(path / "build-manifest.json", "integrated", verify=True)
    inputs = dict(base["optimization_inputs"])
    if (base["build_id"] != SWIFT or any(manifest.file_sha256(ROOT.parent / k) != h for k, h in inputs.items())
            or manifest.file_sha256(path / "file_rq.ko") != base["standard_kvm"]["file_rq_sha256"]):
        raise ValueError("unverified swift parent")
    files = (vmm.SRC, Path(vmm.__file__).resolve(), vmm.VMM)
    if (vmm.BUILD / "vmm.inputs").read_text().split() != [manifest.file_sha256(p) for p in files]:
        raise ValueError("VMM component drift")
    for p in (*files[:2], Path(__file__).resolve()):
        inputs[str(p.relative_to(ROOT.parent))] = manifest.file_sha256(p)
    flags = dict(base["standard_kvm"], build=vmm.NAME, holes=True)
    return path, base, inputs | server.inputs(), flags, ()


def stage(work, base):
    server.stage(work, base)
    dest = work / base["artifacts"]["firecracker"]["path"]
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(vmm.VMM, dest)


if __name__ == "__main__":
    sparse_build.install(vmm.NAME, sources, stage, {"firecracker", "server"})
