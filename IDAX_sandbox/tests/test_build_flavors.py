"""Offline checks for the build and runtime boundary. No real artifacts needed."""
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import tomllib
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from IDAX_sandbox.scripts import build_manifest, configure, prepare
from evaluation.rollout.backends import MAIN_BACKENDS


class BuildFlavors(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def make_manifest(self, flavor):
        root = self.root / flavor
        for relative in build_manifest.artifact_paths(flavor).values():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(relative)
            path.chmod(0o755)
        data = build_manifest.provenance(flavor)
        data.update(artifacts=build_manifest.artifacts(root, flavor),
                    rust_toolchain=prepare.LOCK["rust"])
        data["build_id"] = build_manifest.build_identity(data)
        path = root / "build-manifest.json"
        path.write_text(json.dumps(data))
        return path

    def test_build_pair_and_mode_isolation(self):
        a, b, c = MAIN_BACKENDS
        upstream = self.make_manifest("upstream")
        integrated = self.make_manifest("integrated")
        configs = [configure.render_config(mode, manifest, self.root / mode)
                   for mode, manifest in ((a, upstream), (b, integrated), (c, integrated))]
        for config in configs:
            self.assertEqual(config, tomllib.loads(configure.toml_text(config)))
            self.assertNotIn("free_page_reporting", config["firecracker"])
        for name in ("idax_", "storage_mode", "body_direct_io"):
            self.assertNotIn(name, configure.toml_text(configs[0]))
        self.assertEqual(configs[1]["firecracker"]["storage_mode"], "overlaybd")
        self.assertEqual(configs[2]["firecracker"]["storage_mode"], "idax")
        self.assertNotIn("idax_native", configs[1]["firecracker"])
        self.assertTrue(configs[2]["firecracker"]["idax_require_kvm_source"])
        self.assertEqual(configs[1]["kernel"], configs[2]["kernel"])
        self.assertEqual(configs[1]["tools"], configs[2]["tools"])
        self.assertNotEqual(configs[0]["kernel"], configs[1]["kernel"])
        self.assertEqual(len({c["home_path"] for c in configs}), 3)
        with self.assertRaises(ValueError):
            configure.render_config(a, integrated, self.root / a)

    def test_swapped_binary_and_redirect_are_rejected(self):
        path = self.make_manifest("upstream")
        server = path.parent / "cargo/release/server"
        new = self.root / "new"
        new.write_bytes(server.read_bytes())
        new.chmod(0o755)
        new.replace(server)
        with self.assertRaisesRegex(ValueError, "identity changed"):
            build_manifest.load_manifest(path, "upstream")
        server.rename(new)
        server.symlink_to(new)
        with self.assertRaisesRegex(ValueError, "redirected"):
            build_manifest.load_manifest(path, "upstream")

    def test_content_identity_and_out_of_band_verification(self):
        path = self.make_manifest("upstream")
        data = build_manifest.load_manifest(path, "upstream", verify=True)
        with patch.object(build_manifest, "file_sha256", side_effect=AssertionError("runtime scan")):
            self.assertEqual(build_manifest.load_manifest(path, "upstream"), data)
        record = data["artifacts"]["tools"]
        self.assertEqual(record["sha256"], sha256(b"tools.ext4").hexdigest())
        drive = path.parent / record["path"]
        drive.write_bytes(b"other.ext4")
        os.utime(drive, ns=(drive.stat().st_atime_ns, record["mtime_ns"]))
        # Even with unchanged size and restored mtime the ctime must match.
        with self.assertRaisesRegex(ValueError, "identity changed"):
            build_manifest.load_manifest(path, "upstream")
        # Simulate rebinding the local metadata after a copy with corrupt bytes.
        record["ctime_ns"] = drive.stat().st_ctime_ns
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "identity changed"):
            build_manifest.load_manifest(path, "upstream", verify=True)
        record["sha256"] = prepare.file_sha256(drive)
        self.assertNotEqual(build_manifest.build_identity(data), data["build_id"])
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "build identity"):
            build_manifest.load_manifest(path, "upstream")

    def test_require_locked_hash_for_same_size_inputs(self):
        spec = dict(file="tools.ext4", size=4, sha256=sha256(b"good").hexdigest())
        path = self.root / spec["file"]
        with patch.dict(os.environ, IDAX_INPUTS=str(self.root)):
            path.write_bytes(b"good")
            self.assertEqual(prepare.acquire(spec), path)
            path.write_bytes(b"oops")
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                prepare.acquire(spec)
            self.assertEqual(path.read_bytes(), b"oops")

    def test_private_helper_and_shared_guest_layout(self):
        entries = {"/": ["agentenv", "init"],
                   "/agentenv": ["bin", "envd", "pivot-init", "tools-drive-version"],
                   "/agentenv/bin": ["busybox"]}

        def listing(args, *, text):
            if args[2] == "cat /agentenv/tools-drive-version":
                return "stale\n"
            directory = args[2].removeprefix("ls -p ")
            return "".join(f"/12/100755/0/0/{name}/100/\n"
                           for name in [".", "..", *entries[directory]])

        drive = self.root / "tools.ext4"
        with patch.object(subprocess, "check_output", side_effect=listing):
            build_manifest.check_tools_layout(drive, "upstream")
            with self.assertRaisesRegex(ValueError, "Wrong tools drive"):
                build_manifest.check_tools_layout(drive, "integrated")
            entries["/"].append("idax-guest")
            build_manifest.check_tools_layout(drive, "integrated")
            with self.assertRaisesRegex(ValueError, "tools version"):
                build_manifest.check_tools(drive, "integrated", "0.5.15")
            with self.assertRaisesRegex(ValueError, "Wrong tools drive"):
                build_manifest.check_tools_layout(drive, "upstream")
            for directory in ("/agentenv", "/agentenv/bin"):
                with self.subTest(directory=directory):
                    entries[directory].append("idax-guest")
                    with self.assertRaisesRegex(ValueError, "guest-visible"):
                        build_manifest.check_tools_layout(drive, "integrated")
                    entries[directory].pop()

    def test_reject_false_provenance(self):
        path = self.make_manifest("upstream")
        data = json.loads(path.read_text())
        for key, value in (("patches", ["unexpected.patch"]), ("build_id", "anything"),
                           ("build_flavor", "integrated"), ("envd_version", "0.0.0")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                path.write_text(json.dumps(dict(data, **{key: value})))
                build_manifest.load_manifest(path, "upstream")

    def test_offline_source_and_local_edits(self):
        spec = prepare.LOCK["agentenv"]
        source = self.root / "Cargo.toml"
        source.write_text("[workspace]\n")
        checkout = self.root / "vendor/agentenv-upstream"
        with patch.dict(os.environ, IDAX_INPUTS=str(self.root)), patch.dict(spec):
            with self.assertRaises(FileNotFoundError):
                prepare.prepare_source("agentenv", checkout)
            with tarfile.open(self.root / spec["file"], "w:gz",
                              pax_headers={"comment": spec["commit"]}) as archive:
                archive.add(source, "AgentENV/Cargo.toml")
            spec["sha256"] = prepare.file_sha256(self.root / spec["file"])
            prepare.prepare_source("agentenv", checkout)
            prepare.prepare_source("agentenv", checkout)
            (checkout / "Cargo.toml").write_text("local edits")
            with self.assertRaisesRegex(ValueError, "Unexpected edits"):
                prepare.prepare_source("agentenv", checkout)
            self.assertEqual((checkout / "Cargo.toml").read_text(), "local edits")
            subprocess.run(["git", "-C", checkout, "add", "Cargo.toml"], check=True)
            with self.assertRaisesRegex(ValueError, "Unexpected edits"):
                prepare.prepare_source("agentenv", checkout)


if __name__ == "__main__":
    unittest.main()
