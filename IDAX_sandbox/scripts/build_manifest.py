#!/usr/bin/env python3
"""Bind local artifacts to a flavor. No binary scans during VM startup."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import tempfile
import re

if __package__:
    from .prepare import FLAVORS, LOCK, ROOT, file_sha256, validate_source
else:
    from prepare import FLAVORS, LOCK, ROOT, file_sha256, validate_source


def provenance(flavor, *, fair=False):
    if flavor not in FLAVORS:
        raise ValueError(f"Unknown build flavor: {flavor}")
    upstream = flavor == "upstream"
    assets = dict(LOCK["assets"])
    sources = {"agentenv": LOCK["agentenv"]}
    if fair and upstream:
        locked = json.loads((ROOT / "config/agentenv-fair.lock.json").read_text())
        assets.update(locked["assets"])
        sources["agentenv"] = locked["agentenv"]
    patches = []
    if not upstream:
        for key in ("firecracker", "kernel"):
            del assets[key]
        sources.update({key: LOCK[key] for key in ("firecracker", "linux")})
        patches = [LOCK["storage_patch"], *LOCK["linux"]["patches"], "apply-guest.py",
                   "apply-storage.py", "apply-agentenv.py", "apply-firecracker.py"]
    return dict(manifest_version=2, build_flavor=flavor, sources=sources, patches=patches, assets=assets,
                tools_version=(assets["tools"]["version"] if upstream else
                               (ROOT / "config/tools-version").read_text().strip()),
                envd_version=assets["tools"]["envd"],
                expected_release_prefix=(assets["kernel"].get("release", "6.1.175") if upstream
                                         else "6.19.9-idax-asb-guest"))


def artifact_paths(flavor):
    paths = {key: f"cargo/release/{key}" for key in ("server", "aenv", "uvm-ublk-daemon")}
    paths.update(kernel="kernel/vmlinux", tools="tools.ext4", firecracker="firecracker-target/firecracker",
                 regctl="assets/regctl/" + LOCK["assets"]["regclient"]["version"] + "/regctl")
    for action in ("apply", "commit", "create", "resize"):
        paths[f"overlaybd-{action}"] = f"assets/overlaybd/bin/overlaybd-{action}"
    if flavor == "integrated":
        paths["idax-native"] = "cargo/release/idax-native"
        paths["firecracker"] = "firecracker-target/" + LOCK["target"] + "/release/firecracker"
    return paths


def artifacts(root, flavor, *, hash_contents=True):
    result = {}
    for key, relative in artifact_paths(flavor).items():
        file = root / relative
        if file.resolve() != file or not file.is_file() or file.stat().st_size == 0:
            raise ValueError(f"Missing or redirected {flavor} artifact: {file}")
        if key not in ("kernel", "tools") and not os.access(file, os.X_OK):
            raise ValueError(f"Not executable: {file}")
        st = file.stat()
        result[key] = dict(path=relative, device=st.st_dev, inode=st.st_ino, size=st.st_size,
                           mtime_ns=st.st_mtime_ns, ctime_ns=st.st_ctime_ns)
        if hash_contents:
            result[key]["sha256"] = file_sha256(file)
            if file.stat().st_ctime_ns != st.st_ctime_ns:
                raise ValueError(f"Artifact changed during verification: {file}")
    return result


def build_identity(data):
    """Bind the contents, not local inodes. Historical v1 IDs lacked file hashes."""
    fields = ("path", "size", "sha256") if data.get("manifest_version") == 2 else ("path", "size")
    stable = {key: value for key, value in data.items() if key != "build_id"}
    stable["artifacts"] = {
        key: {field: rec[field] for field in fields}
        for key, rec in data["artifacts"].items()
    }
    return sha256(json.dumps(stable, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def build_inputs(output, flavor, locks):
    # Read only small build inputs here. Never digest VM images or executable files.
    files = [ROOT / name for name in locks]
    if flavor == "integrated":
        files.extend((ROOT.parent / LOCK["storage_patch"], ROOT / "config/tools-version",
                      ROOT / "scripts/build-tools.sh"))
        files.extend(ROOT.parent / name for name in LOCK["linux"]["patches"])
        files.extend(ROOT / "config" / name for name in LOCK["linux"]["configs"])
        files.extend(output / "patches" / name for name in (
            "storage.patch", "agentenv.patch", "guest-discovery.patch", "firecracker.patch"))
        files.extend((output / "guest.config", output / "host.config"))
        for directory in (ROOT.parent / "idaxfs/linux/idax", ROOT / "src/guest-helper/src"):
            files.extend(p for p in directory.iterdir() if p.suffix in (".c", ".h", ".inc", ".rs"))
        files.extend([ROOT.parent / "idaxfs/linux/host-kvm/idax_hints.h",
                      ROOT / "src/guest-platform.inc", ROOT / "src/guest/native_drain.inc"])
    return {str(p.relative_to(ROOT.parent)): sha256(p.read_bytes()).hexdigest() for p in sorted(files)}


def elf_ids(output, records):
    result = {}
    for key, rec in records.items():
        if key == "tools":
            continue
        notes = subprocess.check_output(["readelf", "-n", output / rec["path"]],
                                        env=dict(os.environ, LC_ALL="C"), text=True)
        match = re.search("Build ID: ([0-9a-f]+)", notes)
        if match:
            result[key] = match[1]
    return result


def load_manifest(path, flavor, *, verify=False):
    """Rehash only at build or explicit audit, before any cache or timing controls."""
    path = Path(path).absolute()
    if path.is_symlink() or path.parent.name != flavor:
        raise ValueError(f"Expected an independent {flavor} manifest at {path}")
    data = json.loads(path.read_text())
    for key, expected in provenance(flavor, fair=path.parent.parent.name == "fair").items():
        if data.get(key) != expected:
            raise ValueError(f"Wrong {key} in {path}")
    current = artifacts(path.parent, flavor, hash_contents=verify)
    if not verify:
        for key, record in current.items():
            digest = data.get("artifacts", {}).get(key, {}).get("sha256")
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ValueError(f"Missing SHA-256 for {key} in {path}")
            record["sha256"] = digest
    if data.get("artifacts") != current:
        raise ValueError(f"Artifact identity changed since build: {path}")
    if data.get("build_id") != build_identity(data) or data.get("rust_toolchain") != LOCK["rust"]:
        raise ValueError(f"Missing build identity or wrong toolchain: {path}")
    return data


def check_tools_layout(drive, flavor):
    def entries(directory):
        listing = subprocess.check_output(
            ["debugfs", "-R", f"ls -p {directory}", drive], text=True)
        return {line.split("/")[5] for line in listing.splitlines() if line.startswith("/")} - {".", ".."}

    if (entries("/agentenv") != {"bin", "envd", "pivot-init", "tools-drive-version"}
            or entries("/agentenv/bin") != {"busybox"}):
        raise ValueError(f"Unexpected guest-visible /agentenv layout for {flavor}")
    root = entries("/")
    if not {"init", "agentenv"} <= root or ("idax-guest" in root) != (flavor == "integrated"):
        raise ValueError(f"Wrong tools drive for {flavor}")


def check_tools(drive, flavor, expected, *, fair=False):
    check_tools_layout(drive, flavor)
    release = subprocess.check_output(
        ["debugfs", "-R", "cat /agentenv/tools-drive-version", drive], text=True).strip()
    if release != provenance(flavor, fair=fair)["tools_version"]:
        raise ValueError(f"Unexpected {flavor} tools version: {release}")
    with tempfile.TemporaryDirectory() as tmp:
        binary = Path(tmp) / "envd"
        subprocess.run(["debugfs", "-R", f"dump /agentenv/envd {binary}", drive], check=True)
        binary.chmod(0o755)
        version = subprocess.check_output([binary, "-version"], text=True).strip()
        if version != expected:
            raise ValueError(f"Unexpected envd version: {version}")


def write_manifest(flavor):
    output = ROOT / "build" / flavor
    manifest = provenance(flavor)
    upstream = flavor == "upstream"
    agent = "agentenv-upstream" if upstream else "agentenv"
    spec = dict(LOCK["agentenv"])
    if not upstream:
        spec["patch"] = LOCK["storage_patch"]
    validate_source(ROOT / "vendor" / agent, spec, clean=upstream)
    check_tools(output / "tools.ext4", flavor, manifest["envd_version"])
    rustc = subprocess.check_output(["rustc", "-V"], text=True).strip()
    if rustc.split()[1] != LOCK["rust"]:
        raise ValueError(f"Unexpected Rust toolchain: {rustc}")
    manifest.update(artifacts=artifacts(output, flavor),
                    rust_toolchain=LOCK["rust"], rustc=rustc, cargo_flags=["--release", "--locked"],
                    dependency_locks=[f"vendor/{agent}/Cargo.lock"] + ([] if upstream else
                        ["Cargo.lock", "src/guest-helper/Cargo.lock", "vendor/firecracker/Cargo.lock"]))
    manifest["inputs"] = build_inputs(output, flavor, manifest["dependency_locks"])
    manifest["elf_ids"] = elf_ids(output, manifest["artifacts"])
    manifest["build_id"] = build_identity(manifest)
    path = output / "build-manifest.json"
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(manifest, indent=2) + "\n")
    temp.replace(path)
    print(path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--flavor", choices=FLAVORS, required=True)
    parser.add_argument("--verify", action="store_true",
                        help="Check existing artifacts by SHA-256 without rewriting the manifest")
    args = parser.parse_args()
    if args.verify:
        path = ROOT / "build" / args.flavor / "build-manifest.json"
        print(load_manifest(path, args.flavor, verify=True)["build_id"])
    else:
        write_manifest(args.flavor)
