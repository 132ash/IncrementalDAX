#!/usr/bin/env python3
"""One external sample during a diagnostic replay, after at least one restore.

sudo -n /usr/bin/python3 -IB improvements/standard-kvm/tests/ram_fds.py /absolute/batch A

Use C for the integrated arm. Exit 0 means observed RAM lower flags agree
with the generated RAM config, 1 means inconsistent evidence, 2 means no
sample. No polling, payload reads, global process scan or per-VM attribution.
"""
import argparse
import json
import os
from pathlib import Path
import re
import stat
import uuid


BUILD = Path(__file__).resolve().parents[3] / "IDAX_sandbox/build"
PROC = Path("/proc")
DAEMON = "uvm-ublk-daemon"
ARMS = {"A": ("agentenv-upstream", "upstream"), "C": ("idax-full", "integrated")}


def require(condition):
    if not condition:
        raise ValueError("inconsistent evidence")


def canonical(path):
    require(path.resolve(strict=True) == path)
    return path


def metadata(path):
    require(stat.S_ISREG(canonical(path).stat().st_mode))
    return json.loads(path.read_bytes())


def active_run(batch, arm):
    backend, flavor = ARMS[arm]
    target = metadata(canonical(batch) / "target.json")
    require(target["runtime_root"] == str(batch / "runtime") and target["fair"] is True
            and target["branching_zero"] is True)
    build = "fair" if arm == "A" else target["optimization_build"]
    require(re.fullmatch(r"[a-z0-9-]+", build))
    active = []
    for run in canonical(batch / "runtime" / backend).iterdir():
        if not re.fullmatch(r"[a-f0-9]{16}", run.name):
            continue
        try:
            entry = metadata(run / "service-identity.json")
            if entry["ready"] is not True:
                continue
            group = Path(entry["cgroup"])
            require(re.fullmatch(r"/sys/fs/cgroup/asb-eval-[a-f0-9]{32}", str(group)))
            info = canonical(group).stat()
        except FileNotFoundError:
            continue
        profile = entry["profile"]
        require(profile["name"] == backend and profile["build_flavor"] == flavor
                and profile["fair"] is True and [info.st_dev, info.st_ino] == entry["cgroup_identity"])
        active.append((run, group, entry, BUILD / build / flavor / "cargo/release"))
    if not active:
        raise FileNotFoundError
    require(len(active) == 1)
    return active[0]


def check_process(proc, group, run, binary):
    require((proc / "cgroup").read_text().strip() == "0::/" + group.name
            and (proc / "exe").samefile(binary))
    args = (proc / "cmdline").read_bytes().decode().rstrip("\0").split("\0")
    expected = {"--config": run / "service.toml"}
    if binary.name == DAEMON:
        expected["--global-config"] = run / "service/overlaybd/overlaybd-global.json"
    for flag, target in expected.items():
        require(args.count(flag) == 1 and not any(arg.startswith(flag + "=") for arg in args))
        require(Path(args[args.index(flag) + 1]).resolve(strict=True) == target)
    return (proc / "stat").read_text().rsplit(")", 1)[1].split()[19]


def owned_daemon(run, group, entry, binaries):
    info = group.stat()
    require([info.st_dev, info.st_ino] == entry["cgroup_identity"])
    members = (group / "cgroup.procs").read_text().split()
    server = entry["pid"]
    require(type(server) is int and str(server) in members)
    ticks = check_process(PROC / str(server), group, run, binaries / "server")
    require(entry["identity"] == dict(pid=server, start_ticks=ticks,
                                     boot_id=(PROC / "sys/kernel/random/boot_id").read_text().strip()))
    found = []
    for pid in set(members):
        proc = PROC / pid
        try:
            if (proc / "comm").read_text().strip() == DAEMON:
                found.append((proc, check_process(proc, group, run, binaries / DAEMON)))
        except FileNotFoundError:
            continue
    if not found:
        raise FileNotFoundError
    require(len(found) == 1)
    return found[0]


def committed_layers(run, arm):
    store = run / "service/snapshot-store/repository"
    directory = store / ("snapshots" if arm == "A" else "catalog/records")
    memory, roots = {}, set()
    for item in canonical(directory).iterdir():
        name = item.name if arm == "A" else item.name.removesuffix(".json")
        if not re.fullmatch(r"[a-f0-9-]{36}", name) or str(uuid.UUID(name)) != name:
            continue
        if arm == "A":
            record = metadata(item / "snapshot.json")["manifest"]
        else:
            catalog = metadata(item)
            require(catalog["id"] == name)
            record = catalog.get("committed")
            if not record:
                continue
        for layer in record["rootfs_layers"]:
            if "Managed" in layer:
                roots.add(layer["Managed"]["digest"])
        for layer in record["memory_layers"]:
            digest, size = layer["digest"], layer["size"]
            require(re.fullmatch(r"sha256:[0-9a-f]{64}", digest) and type(size) is int and size > 0
                    and memory.setdefault(digest, size) == size)
    require(not roots.intersection(memory))
    files = set()
    for digest, size in memory.items():
        path = store / "managed-layers" / (digest.replace(":", "_") + ".overlaybd.commit")
        info = canonical(path).stat()
        require(stat.S_ISREG(info.st_mode) and info.st_size == size)
        files.add((info.st_dev, info.st_ino, size))
    require(len(files) == len(memory))
    return files


def sample_fds(proc, layers):
    seen = set()
    direct = buffered = other = 0
    for fd in (proc / "fd").iterdir():
        try:
            before = fd.stat()
            key = (before.st_dev, before.st_ino, before.st_size)
            if key not in layers:
                continue
            fields = dict(line.split(":", 1) for line in
                          (proc / "fdinfo" / fd.name).read_text().splitlines() if ":" in line)
            after = fd.stat()
            require(int(fields["ino"]) == before.st_ino and os.path.samestat(before, after)
                    and before.st_size == after.st_size)
            flags = int(fields["flags"], 8)
        except FileNotFoundError:
            continue
        seen.add(key)
        if flags & (os.O_ACCMODE | os.O_PATH):
            other += 1
        elif flags & os.O_DIRECT:
            direct += 1
        else:
            buffered += 1
    return dict(catalog_layers=len(layers), open_layers=len(seen), direct_ro_fds=direct,
                buffered_ro_fds=buffered, other_fds=other)


def observe(batch, arm):
    session = active_run(batch, arm)
    run = session[0]
    daemon = owned_daemon(*session)
    config = run / "service/overlaybd"
    root = metadata(config / "overlaybd-global.json")["ioEngine"]
    ram = metadata(config / "mem-overlaybd-global.json")["ioEngine"]
    require(all(type(x) is int and x in (0, 2) for x in (root, ram)))
    counts = sample_fds(daemon[0], committed_layers(run, arm))
    require(owned_daemon(*session) == daemon)
    if not counts["open_layers"]:
        status = "NO_SAMPLE"
    elif counts["other_fds"] or counts["buffered_ro_fds" if ram == 2 else "direct_ro_fds"]:
        status = "MISMATCH"
    else:
        status = "MATCH"
    return dict(status=status, root_io_engine=root, ram_io_engine=ram, **counts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    parser.add_argument("arm", choices=ARMS)
    args = parser.parse_args()
    try:
        result = observe(args.batch, args.arm)
    except (FileNotFoundError, ProcessLookupError):
        result = dict(status="NO_SAMPLE")
    except (OSError, ValueError, RuntimeError, KeyError, IndexError, TypeError):
        result = dict(status="INVALID")
    print(json.dumps(dict(arm=args.arm, **result), sort_keys=True))
    return {"MATCH": 0, "NO_SAMPLE": 2}.get(result["status"], 1)


if __name__ == "__main__":
    raise SystemExit(main())
