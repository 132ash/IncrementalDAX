#!/usr/bin/env python3
"""Generate an AgentENV configuration for one backend and one runtime."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
from evaluation.rollout.backends import (IDAX, KERNEL_BASELINE, PROFILES, UPSTREAM,
                                         a_options, add_a_arguments, get_profile)
from IDAX_sandbox.scripts.build_manifest import load_manifest


def runtime_artifacts(backend, manifest_path):
    """B replaces only the guest kernel. Its combined identity cannot alias A or C."""
    path = Path(manifest_path).absolute()
    manifest = load_manifest(path, get_profile(backend)['build_flavor'])
    paths = {key: str(path.parent / value['path']) for key, value in manifest['artifacts'].items()}
    if backend == KERNEL_BASELINE:
        other = path.parent.parent / 'integrated/build-manifest.json'
        integrated = load_manifest(other, 'integrated')
        kernel = integrated['artifacts']['kernel']
        paths['kernel'] = str(other.parent / kernel['path'])
        identity = [backend, manifest['build_id'], kernel['sha256']]
        manifest = dict(manifest, artifacts=dict(manifest['artifacts'], kernel=kernel),
                        expected_release_prefix=integrated['expected_release_prefix'],
                        build_id=sha256(json.dumps(identity).encode()).hexdigest())
    return manifest, paths


def render_config(backend: str, manifest_path: Path, output: Path, *,
                  a_direct_io=None, a_damon=True, legacy_overlay=False, fair=False, memory_mib=None) -> dict:
    profile = get_profile(backend, a_direct_io=a_direct_io, a_damon=a_damon, fair=fair)
    manifest, paths = runtime_artifacts(backend, manifest_path)
    output = Path(output).absolute()
    root = Path(manifest_path).absolute().parent
    boot = "console=ttyS0 reboot=k panic=1 pci=off mitigations=off init=/init"
    fc = dict(binary_path=paths["firecracker"], socket_timeout_secs=15,
              boot_args=(boot + " " + profile["boot_args_append"]).strip())
    overlay = dict(runtime_upper_mode="hybridLogStructured", download_enable=False)
    if profile["storage_mode"] == "idax":
        fc.update(storage_mode="overlaybd" if legacy_overlay else profile["storage_mode"])
        overlay.update(body_direct_io=profile["body_direct_io"])
    if fc.get("storage_mode") == "idax":
        fc.update(idax_native=paths["idax-native"], idax_cache=str(output / "native-cache"),
                  idax_require_kvm_source=True, idax_broker=str(ROOT / "scripts/broker.py"))
    config = dict(home_path=str(output / "service"), runtime_path=str(output / "sockets"),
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
                # Keep the upstream converted-image maintenance cadence. Snapshot
                # deletion and the native runtime collector are independent.
                image=dict(cache=dict(root_dir=str(output / "service/image-cache"),
                                      gc=dict(enabled=True, interval_secs=1800, min_age_secs=600))),
                p2p=dict(enabled=False), observability=dict(enabled=False))
    if fair:
        from evaluation.rollout.vm.damon import configure_damon
        upstream = profile['build_flavor'] == 'upstream'
        configure_damon(config, memory_mib, upstream=upstream)
        config['pool']['network'].update(enabled=False, startup_prewarm=False)
        if upstream:
            overlay.update(upper_direct_io=True)
            config['memory_snapshot'].pop('compression_enabled')
            config['image']['resolver'] = dict(publish_pulled_images=False)
            config['snapshot'] = dict(repository_backend='posix_fs', p2p_enabled=False,
                                      publish_compression=dict(enabled=False))
    if profile['build_flavor'] == 'upstream' and profile['lower_direct_io']:
        from evaluation.rollout.vm.upstream_io import install_launcher
        output.mkdir(parents=True, exist_ok=True)
        install_launcher(config, output)
    return config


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
    options.add_argument("--backend", choices=PROFILES)
    add_a_arguments(parser)
    options.add_argument("--mode", choices=["overlaybd", "idax"], help="legacy development setup")
    parser.add_argument("--allow-unpatched-host", action="store_true", help="legacy development only")
    args = parser.parse_args()
    if args.allow_unpatched_host and args.mode != "idax":
        parser.error("--allow-unpatched-host requires the development option --mode idax")
    backend = args.backend or (IDAX if args.mode else UPSTREAM)
    if backend != UPSTREAM and (args.a_direct_io or args.a_damon):
        parser.error("A switches require --backend agentenv-upstream")
    flags = a_options({}, args)
    profile = get_profile(backend, **flags)
    if args.mode == "overlaybd":
        profile["env"] = {}
    manifest = ROOT / "build" / profile["build_flavor"] / "build-manifest.json"
    run = (Path(os.environ.get("IDAX_SANDBOX_RUN_ROOT", ROOT)) if args.mode else ROOT) / "runtime"
    if not args.mode:
        run = run / backend / uuid.uuid4().hex[:12]
    run.mkdir(parents=True, exist_ok=bool(args.mode))
    config = render_config(backend, manifest, run, **flags, legacy_overlay=args.mode == "overlaybd")
    if args.mode:
        config["home_path"] = str(run / "aenv")
        config["image"]["cache"]["root_dir"] = str(run / "aenv/image-cache")
        mode = os.environ.get("IDAX_IMAGE_GC", "off")
        if mode not in ("on", "off"):
            parser.error("IDAX_IMAGE_GC must be on or off")
        config["image"]["cache"]["gc"].update(enabled=mode == "on", interval_secs=1, min_age_secs=0)
        if args.allow_unpatched_host:
            config["firecracker"]["idax_require_kvm_source"] = False
    path = run / ((args.mode or "service") + ".toml")
    path.write_text(toml_text(config))
    path.with_suffix(".env.json").write_text(json.dumps(profile["env"], indent=2) + "\n")
    print(path)


if __name__ == "__main__":
    main()
