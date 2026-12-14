#!/usr/bin/env python3
"""Rebuild the two offline images in localhost:15000 using regctl, dpkg-deb and gzip.

Run python3 evaluation/workloads/tools/prepare_hf_c4_images.py --fetch once to
cache missing upstream images, .debs and model files. Omit --fetch for local-only rebuilds.
No Docker daemon, guest apt install or package maintainer scripts are needed.
"""
import argparse
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[1]
TASKS = ("hf-model-inference", "reshard-c4-data")
LOCK = Path(__file__).with_name("hf_c4_tools.lock.json")
REGCTL = ROOT.parents[1] / "IDAX_sandbox/build/upstream/assets/regctl/v0.11.5/regctl"


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def checked(data, expected):
    actual = digest(data)
    if actual != expected:
        raise ValueError(f"expected {expected}, got {actual}")
    return data


def pack_tools(root, lock):
    # Both Debian slim images have a merged /usr. Copy only the selected
    # commands and missing SONAMEs, dereferencing package-local symlinks.
    files = [Path("bin") / name for name in lock["commands"]]
    files += [Path("lib/x86_64-linux-gnu") / name for name in lock["libraries"]]
    files += [path.relative_to(root / "usr") for path in root.glob("usr/share/doc/*/copyright")]
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for path in sorted(files):
            src = root / path
            if not src.exists():
                src = root / "usr" / path
            src.resolve(strict=True).relative_to(root.resolve())
            info = tarfile.TarInfo(f"usr/{path}")
            info.mode = 0o755 if path.parts[0] == "bin" else 0o644
            info.size = src.stat().st_size
            with src.open("rb") as f:
                tar.addfile(info, f)
    return buf.getvalue()


def build_layer(cache, fetch):
    lock = json.loads(LOCK.read_text())
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        for name, sha in lock["packages"].items():
            path = cache / Path(name).name
            if not path.exists():
                if not fetch:
                    raise FileNotFoundError(f"{path} missing, populate the cache with --fetch")
                with urlopen(lock["repository"] + name, timeout=60) as response:
                    path.write_bytes(checked(response.read(), "sha256:" + sha))
            else:
                checked(path.read_bytes(), "sha256:" + sha)
            subprocess.run(["dpkg-deb", "-x", path, tmp], check=True)
        raw = pack_tools(Path(tmp), lock)
    return digest(raw), subprocess.check_output(["gzip", "-n", "-6"], input=raw)


def pack_inputs(inputs, assets, cache, fetch=False):
    """Package only the locked source files. Deployment stays part of the task."""
    from fetch_public_trajectories import Client
    client = Client(cache, offline=not fetch, timeout=120)
    locked = {row["cache_key"]: row for row in assets["assets"]}
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        directory = tarfile.TarInfo("opt/asb-input")
        directory.type, directory.mode = tarfile.DIRTYPE, 0o755
        tar.addfile(directory)
        seen = set()
        for item in sorted(inputs, key=lambda i: i["destination"]):
            dst, key = item["destination"], item["cache_key"]
            if not re.fullmatch(r"/opt/asb-input/[A-Za-z0-9_][A-Za-z0-9_.-]*", dst) or dst in seen:
                raise ValueError("invalid static input destination")
            seen.add(dst)
            row = locked[key]
            if any(item[k] != row[k] for k in ("sha256", "bytes")):
                raise ValueError("unlocked static input")
            path = client.get(row["url"], key, row["sha256"], max_bytes=row["bytes"])
            if path.stat().st_size != row["bytes"]:
                raise ValueError("incorrect static input size")
            info = tarfile.TarInfo(dst[1:])
            info.size, info.mode = row["bytes"], 0o444
            with path.open("rb") as f:
                tar.addfile(info, f)
    return buf.getvalue()


def encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def derive(manifest, config, diff_id, layer, *, history="COPY offline tools from hf_c4_tools.lock.json"):
    if (config["os"], config["architecture"]) != ("linux", "amd64"):
        raise ValueError("expected linux/amd64")
    config["rootfs"]["diff_ids"].append(diff_id)
    config["history"].append({"created_by": history})
    body = encode(config)
    manifest["config"].update(digest=digest(body), size=len(body))
    manifest["layers"].append({"mediaType": manifest["layers"][0]["mediaType"],
                               "size": len(layer), "digest": digest(layer)})
    return body, encode(manifest)


def prepare(task, regctl, fetch, diff_id, layer, asset_cache):
    spec = json.loads((ROOT / "tasks" / task / "manifest.json").read_text())
    assets = json.loads((ROOT / "tasks" / task / "assets.lock.json").read_text())
    recipe = assets["image_recipe"]
    checked(layer, recipe["layer_digest"])
    repo = f"localhost:15000/pilot/{task}"
    image_lock = spec["image"]
    if image_lock != assets["image"] or image_lock["reference"] != repo + "@" + image_lock["digest"]:
        raise ValueError(f"{task} image reference differs from locked local digest")
    upstream = spec["compatibility"]["historical_image"]
    parent = repo + "@" + recipe["platform_manifest_digest"]

    def reg(*args, data=None):
        return subprocess.check_output([regctl, "--host", "reg=localhost:15000,tls=disabled", *args],
                                       input=data)

    def publish(kind, expected, body, image, blob):
        # A clean registry must also support frozen campaigns that still upload
        # the weights at startup. Existing tags are verified and never replaced.
        checked(image, expected)
        name = "offline-" + kind + "-" + expected[7:19]
        tag = repo + ":" + name
        if name not in reg("tag", "ls", repo).decode().splitlines():
            for part in (blob, body):
                reg("blob", "put", repo, "--digest", digest(part), data=part)
            reg("manifest", "put", tag, "--content-type", manifest["mediaType"], data=image)
        checked(reg("manifest", "get", tag, "--format", "raw-body"), expected)
        return tag

    try:
        source = reg("manifest", "get", parent, "--format", "raw-body")
    except subprocess.CalledProcessError:
        if not fetch:
            raise
        reg("image", "copy", "--platform", "linux/amd64", upstream["reference"],
            repo + ":source-" + upstream["digest"][7:19])
        source = reg("manifest", "get", parent, "--format", "raw-body")
    manifest = json.loads(checked(source, recipe["platform_manifest_digest"]))
    sha = manifest["config"]["digest"]
    config = json.loads(checked(reg("blob", "get", repo, sha), sha))
    body, image = derive(manifest, config, diff_id, layer)
    inputs = spec["execution"].get("static_inputs", [])
    tools_digest = recipe["tools_image_digest"] if inputs else image_lock["digest"]
    tag = publish("tools", tools_digest, body, image, layer)
    if inputs:
        raw = pack_inputs(inputs, assets, asset_cache, fetch)
        packed = subprocess.check_output(["gzip", "-n", "-6"], input=raw)
        checked(packed, recipe["source_layer_digest"])
        body, image = derive(manifest, config, digest(raw), packed, history="COPY locked inputs /opt/asb-input/")
        tag = publish("inputs", image_lock["digest"], body, image, packed)
    print(tag, image_lock["reference"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fetch", action="store_true", help="allow upstream downloads for missing inputs")
    parser.add_argument("--cache", type=Path, default=ROOT / ".artifacts/hf-c4-debs")
    parser.add_argument("--asset-cache", type=Path, default=ROOT / ".artifacts/public")
    parser.add_argument("--regctl", default=str(REGCTL) if REGCTL.exists() else "regctl")
    args = parser.parse_args()
    diff_id, layer = build_layer(args.cache, args.fetch)
    for task in TASKS:
        prepare(task, args.regctl, args.fetch, diff_id, layer, args.asset_cache)


if __name__ == "__main__":
    main()
