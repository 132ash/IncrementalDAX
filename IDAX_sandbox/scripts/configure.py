#!/usr/bin/env python3
"""Generate an AgentENV configuration for one backend and one runtime."""
import argparse
import json
import os
from pathlib import Path
import sys
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
from evaluation.rollout.backends import IO_DIAGNOSTICS, MAIN_BACKENDS, UPSTREAM, get_profile
from IDAX_sandbox.scripts.build_manifest import load_manifest


def render_config(backend: str, manifest_path: Path, output: Path) -> dict:
    profile = get_profile(backend)
    manifest_path = Path(manifest_path).absolute()
    manifest = load_manifest(manifest_path, profile["build_flavor"])
    output = Path(output).absolute()
    root = manifest_path.parent
    paths = {key: str(root / value["path"]) for key, value in manifest["artifacts"].items()}
    boot = "console=ttyS0 reboot=k panic=1 pci=off mitigations=off init=/init"
    fc = dict(binary_path=paths["firecracker"], socket_timeout_secs=15,
              boot_args=(boot + " " + profile["boot_args_append"]).strip())
    overlay = dict(runtime_upper_mode="hybridLogStructured", download_enable=False)
    if backend != UPSTREAM:
        fc.update(storage_mode=profile["storage_mode"])
        overlay.update(body_direct_io=profile["body_direct_io"])
    if profile["storage_mode"] == "idax":
        fc.update(idax_native=paths["idax-native"], idax_cache=str(output / "native-cache"),
                  idax_require_kvm_source=True, idax_broker=str(ROOT / "scripts/broker.py"))
    return dict(home_path=str(output / "service"), runtime_path=str(output / "sockets"),
                deps_path=str(root / "assets"), virtualization_mode="kvm",
                firecracker=fc, kernel=dict(image_path=paths["kernel"]),
                tools=dict(version=manifest["tools_version"], drive_path=paths["tools"]),
                envd=dict(version=manifest["envd_version"]),
                ublk=dict(daemon_binary_path=paths["uvm-ublk-daemon"],
                          daemon_metrics_listen_addr="", overlaybd=overlay),
                pool=dict(firecracker=dict(enabled=False, startup_prewarm=False),
                          block=dict(enabled=False, startup_prewarm=False),
                          network=dict(maintenance_enabled=False)),
                memory_snapshot=dict(track_dirty_pages=True, compression_enabled=False,
                                     background_download=dict(enable=False)),
                image=dict(cache=dict(root_dir=str(output / "service/image-cache"),
                                      gc=dict(enabled=True, interval_secs=1, min_age_secs=0))),
                p2p=dict(enabled=False), observability=dict(enabled=False))


def toml_text(values, parent=""):
    lines = [f"{key} = {json.dumps(value, ensure_ascii=False)}"
             for key, value in values.items() if not isinstance(value, dict)]
    for key, value in values.items():
        if isinstance(value, dict):
            name = parent + key
            lines += ["", f"[{name}]", toml_text(value, name + ".").rstrip()]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--backend", choices=(*MAIN_BACKENDS, *IO_DIAGNOSTICS),
                         help="buffered affects root and RAM snapshots. resident reuses hot immutable pages")
    options.add_argument("--mode", choices=["overlaybd", "idax"], help="legacy development setup")
    parser.add_argument("--allow-unpatched-host", action="store_true", help="legacy development only")
    args = parser.parse_args()
    if args.allow_unpatched_host and args.mode != "idax":
        parser.error("--allow-unpatched-host requires the development option --mode idax")
    backend = args.backend or {"idax": "idax-full", "overlaybd": "overlaybd-preserve",
                               None: UPSTREAM}[args.mode]
    profile = get_profile(backend)
    manifest = ROOT / "build" / profile["build_flavor"] / "build-manifest.json"
    run = (Path(os.environ.get("IDAX_SANDBOX_RUN_ROOT", ROOT)) if args.mode else ROOT) / "runtime"
    if not args.mode:
        run = run / backend / uuid.uuid4().hex[:12]
    config = render_config(backend, manifest, run)
    if args.mode:
        config["home_path"] = str(run / "aenv")
        config["image"]["cache"]["root_dir"] = str(run / "aenv/image-cache")
        mode = os.environ.get("IDAX_IMAGE_GC", "off")
        if mode not in ("on", "off"):
            parser.error("IDAX_IMAGE_GC must be on or off")
        config["image"]["cache"]["gc"]["enabled"] = mode == "on"
        if args.allow_unpatched_host:
            config["firecracker"]["idax_require_kvm_source"] = False
    run.mkdir(parents=True, exist_ok=bool(args.mode))
    path = run / ((args.mode or "service") + ".toml")
    path.write_text(toml_text(config))
    path.with_suffix(".env.json").write_text(json.dumps(profile["env"], indent=2) + "\n")
    print(path)


if __name__ == "__main__":
    main()
