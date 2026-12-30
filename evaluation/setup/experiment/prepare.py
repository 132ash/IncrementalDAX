"""Share sealed image inodes, never a service, private metadata, cache key or FLUSH audit."""
import argparse
import asyncio
import json
from pathlib import Path

from evaluation.workloads.inputs import workload
from evaluation.workloads.runner.backends import (
    BRANCH_VARIANTS, CLEAR_BUILD, DEMAND_BUILD, READAHEAD_BUILD, READAROUND_BUILD, SHARED_READ_BUILDS, STREAM_BUILD, get_profile,
)
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.host import ready
from evaluation.workloads.runner.runtime import load_asb_runtime, resolve_target
from evaluation.workloads.runner.vm.flush_audit import observed

IDENTITY = ("device", "inode", "size", "mtime_ns")
SWITCHES = ("IDAX_INCREMENTAL_DAX", "IDAX_CAPTURE_HANDOFF")


def read(path):
    return json.loads(Path(path).read_bytes())


def config(seed):
    check(seed.is_absolute() and seed == seed.resolve(strict=True)
          and not seed.is_relative_to(Path(__file__).resolve().parents[3]), "expected a private absolute seed")
    cfg = read(seed / "target.json")
    required = dict(fair=True, branching_zero=True, require_prepared=True, drop_host_caches=False,
                    replay_vcpus=1, replay_guest_mib=4096, image_cache_root=str(seed / "prepared-caches"),
                    runtime_root=str(seed / "runtime"))
    check(required.items() <= cfg.items() and "repeat_of" not in cfg
          and cfg["optimization_build"] in (READAHEAD_BUILD, STREAM_BUILD, CLEAR_BUILD, *SHARED_READ_BUILDS, DEMAND_BUILD, READAROUND_BUILD),
          "unexpected seed")
    return cfg


def recipe(spec, manifest):
    """Only compare binary contents after each installation has passed its own identity checks."""
    backend = spec["backend"]
    check(backend in (BRANCH_VARIANTS["S"], BRANCH_VARIANTS["C"]) and spec["storage_mode"] == "idax"
          and spec["build_id"] == manifest["build_id"]
          and spec["guest_kernel_sha256"] == manifest["artifacts"]["kernel"]["sha256"], "foreign build")
    env = dict(spec["conversion_env"])
    for key in SWITCHES:
        check(env.pop(key) == ("off" if backend == BRANCH_VARIANTS["S"] else "on"), "unexpected arm")
    binary_hashes = {k: v["sha256"] for k, v in manifest["artifacts"].items() if k != "kernel"}
    out = {k: v for k, v in spec.items() if k not in ("backend", "build_id", "guest_kernel_sha256")}
    return dict(out, conversion_env=env, binaries=binary_hashes)


def inventory(prepared):
    """Use actual inode identity including mtime, not file names or lengths alone."""
    root = Path(prepared["root"])
    data, metadata = {}, {}
    for row in prepared["files"]:
        name = row["path"]
        path = root / name
        check(not Path(name).is_absolute() and path.resolve(strict=True) == path and path.is_relative_to(root)
              and name not in data and name not in metadata and row["metadata"] is (path.suffix == ".json"),
              "invalid prepared file")
        st = path.stat()
        key = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        check(key == tuple(row[k] for k in IDENTITY) and path.is_file() and not st.st_mode & 0o222,
              "modified or writable prepared file")
        if row["metadata"]:
            metadata[name] = key[:2]
        else:
            data[name] = key
    check(data and metadata, "empty cache")
    return data, metadata


def normalized_metadata(prepared, names):
    """Undo install_cache path rebasing only after validating catalog references."""
    root = Path(prepared["root"])
    aliases = (str(root), prepared.get("runtime_alias"))
    files = {row["path"]: [row[k] for k in IDENTITY] for row in prepared["files"]}

    def relative(value):
        if isinstance(value, dict):
            return {k: relative(v) for k, v in value.items()}
        if isinstance(value, list):
            return [relative(v) for v in value]
        if isinstance(value, str):
            for alias in aliases:
                if alias and (value == alias or value.startswith(alias + "/")):
                    return str(Path(value).relative_to(alias))
        return value

    metadata = {name: relative(read(root / name)) for name in names}
    for entry in metadata.get("native-cache/catalog.json", []):
        check(entry["root"] in files, "foreign native root")
        for item in entry["key"]["files"]:
            # Installed JSON has a new inode and possibly a different length.
            check(item["path"] in files and item.pop("identity") == files[item["path"]],
                  "wrong native catalog identity")
    return metadata


def pair(source, dest):
    payload, private = inventory(source)
    linked, copied = inventory(dest)
    check(payload == linked and private.keys() == copied.keys(), "different image backing")
    check(set(private.values()).isdisjoint(copied.values()), "shared mutable metadata")
    check(normalized_metadata(source, private) == normalized_metadata(dest, copied),
          "different image metadata")
    check(source["preparation_cgroup"] != dest["preparation_cgroup"], "reused preparation service")


def verify(target):
    expected = target["expected_prepared"]
    root = Path(expected["root"])
    prep = read(root / "prepared.json")
    check(all(prep[k] == v for k, v in expected.items()) and prep["cleanup"] == read(root / "preparation-cleanup.json")
          and prep["cleanup"]["credentials_removed"]
          and not any(v for k, v in prep["cleanup"].items() if k != "credentials_removed"),
          "unverified preparation")
    flush, = prep["flush_audits"]
    check([flush] == read(root / "flush-audits.json") and observed(flush)
          and flush["backend"] == target["backend"] and flush["build_id"] == target["build_id"]
          and flush["boot_id"] == Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
          "missing independent FLUSH")
    inventory(prep)
    return prep


def compare_vmm(parent, child):
    """Permit only the known stream -> readaround substitution, including identical kernel."""
    from evaluation.setup.sparse_build import changed
    flags = parent["standard_kvm"]
    check(flags["build"] == STREAM_BUILD and flags["stream"] and
          child["standard_kvm"] == dict(flags, build=READAROUND_BUILD, readaround=True)
          and parent["artifacts"].keys() == child["artifacts"].keys()
          and changed(child["artifacts"], parent) == {"firecracker"}
          and parent["optimization_inputs"].items() <= child["optimization_inputs"].items()
          and parent["parent_build_id"] == child["parent_build_id"], "unexpected VMM comparison")


async def prepare(seed, tasks, source=None):
    cfg = config(seed)
    vmm = cfg["optimization_build"] == READAROUND_BUILD
    if source:
        old = config(source)
        check(seed != source and old["optimization_build"] == (STREAM_BUILD if vmm else READAHEAD_BUILD)
              and (vmm or cfg["optimization_build"] in (STREAM_BUILD, DEMAND_BUILD)) and
              dict(old, **{k: cfg[k] for k in ("runtime_root", "image_cache_root", "optimization_build")}) == cfg,
              "unexpected source or target differences")
    runtime = load_asb_runtime()
    for task in tasks:
        base = reference = None
        if source:
            _, t, _ = await ready(source / "target.json", task, "S", replay=True)
            base = verify(t)
            parent = read(t["manifest_path"])
            reference = recipe(base["spec"], parent)
        for arm in "SC":
            backend = BRANCH_VARIANTS[arm]
            target = resolve_target(backend, cfg)
            kernel = runtime.load_kernel_profile(target["kernel_profile"])
            work = workload(task, memory_mib=cfg["replay_guest_mib"], vcpu=cfg["replay_vcpus"])
            _, spec = runtime.cache_key(target, get_profile(backend, fair=True), kernel, [work])
            manifest = read(target["manifest_path"])
            current = recipe(spec, manifest)
            if source and vmm and arm == "S":
                compare_vmm(parent, manifest)
                reference["binaries"]["firecracker"] = manifest["artifacts"]["firecracker"]["sha256"]
            check(reference is None or reference == current, "different conversion or non-kernel binaries")
            installed = {}

            def install(directory):
                inventory(base)
                installed.update(runtime.install_cache(base, directory), require_prepared=True)

            _, t, _ = await ready(seed / "target.json", task, arm, build=True,
                                  prepare_local=install if base else None)
            prep = verify(t)
            check(prep["spec"] == spec, "recipe changed during preparation")
            if installed:
                runtime.validate_installed(installed, prep["root"])
            if base:
                pair(base, prep)
            if arm == "S":
                base, reference = prep, current
            print(arm, task, prep["root"], flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("seed", type=Path)
    parser.add_argument("tasks", nargs="+")
    parser.add_argument("--source", type=Path)
    args = parser.parse_args()
    asyncio.run(prepare(args.seed, args.tasks, args.source))


if __name__ == "__main__":
    main()
