"""Exercise the two locked offline images without a registry or Debian mirrors."""
import io
import json
from pathlib import Path
import subprocess
import tarfile

import pytest

import prepare_hf_c4_images as recipe
from evaluation.workloads.contracts import adapter_spec


def test_layer_only_adds_selected_files_and_is_deterministic(tmp_path):
    binaries = tmp_path / "bin"
    binaries.mkdir()
    (binaries / "ps").write_bytes(b"ps")
    (binaries / "unrelated").write_bytes(b"extra")
    libs = tmp_path / "usr/lib/x86_64-linux-gnu"
    libs.mkdir(parents=True)
    (libs / "lib.so.1").write_bytes(b"shared object")
    (libs / "lib.so").symlink_to("lib.so.1")
    lock = {"commands": ["ps"], "libraries": ["lib.so"]}
    data = recipe.pack_tools(tmp_path, lock)
    (binaries / "ps").touch()
    assert recipe.pack_tools(tmp_path, lock) == data
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        assert tar.getnames() == ["usr/bin/ps", "usr/lib/x86_64-linux-gnu/lib.so"]
        assert tar.getmember("usr/bin/ps").mode == 0o755
        assert tar.extractfile("usr/lib/x86_64-linux-gnu/lib.so").read() == b"shared object"
        assert all(item.mtime == 0 for item in tar)


def test_bad_or_missing_cache_fails_before_extraction(tmp_path):
    with pytest.raises(FileNotFoundError, match="--fetch"):
        recipe.build_layer(tmp_path, False)
    name = next(iter(json.loads(recipe.LOCK.read_text())["packages"]))
    (tmp_path / Path(name).name).write_bytes(b"bad package")
    with pytest.raises(ValueError, match="expected sha256"):
        recipe.build_layer(tmp_path, False)


@pytest.mark.parametrize("kind", ["oci", "docker"])
def test_image_preserves_base_layers_and_environment(kind):
    base = {"mediaType": kind, "digest": "old", "size": 4}
    manifest = {"layers": [base], "config": {"mediaType": kind}}
    config = {"os": "linux", "architecture": "amd64", "rootfs": {"diff_ids": ["base"]},
              "history": [], "config": {"WorkingDir": "/app"}}
    body, image = recipe.derive(manifest, config, "diff", b"packed")
    result = json.loads(image)
    assert result["layers"] == [base, {"mediaType": kind, "digest": recipe.digest(b"packed"), "size": 6}]
    assert result["config"] == {"mediaType": kind, "digest": recipe.digest(body), "size": len(body)}
    assert json.loads(body)["rootfs"]["diff_ids"] == ["base", "diff"]
    assert json.loads(body)["config"] == {"WorkingDir": "/app"}


@pytest.mark.parametrize("task", recipe.TASKS)
def test_locked_offline_bootstrap_rejects_missing_tool(task, tmp_path):
    root = recipe.ROOT / "tasks" / task
    spec = json.loads((root / "manifest.json").read_text())
    assert spec["image"] == json.loads((root / "assets.lock.json").read_text())["image"]
    assert adapter_spec(root)["image"]["reference"].startswith("docker.io/alexgshaw/")
    assert spec["execution"]["network"] == "offline"
    probe = spec["execution"]["bootstrap"][0]
    commands = json.loads(recipe.LOCK.read_text())["commands"]
    assert {"ps", "free", "curl", "ss"} <= set(commands)

    def run():
        return subprocess.run(["/bin/bash", "-c", probe], env={"PATH": str(tmp_path)}).returncode

    for cmd in commands:
        (tmp_path / cmd).symlink_to("/bin/true")
    assert run() == 0
    for cmd in commands:
        (tmp_path / cmd).unlink()
        assert run() != 0
        (tmp_path / cmd).symlink_to("/bin/true")
