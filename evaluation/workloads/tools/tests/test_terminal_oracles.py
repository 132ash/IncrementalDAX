"""Offline checks of the Terminal-Bench task contracts. No registry or guest needed."""
import hashlib
import io
from pathlib import Path
import runpy
import shutil
import subprocess
import tarfile

import pytest

from common import ROOT, read_json, write_json
import prepare_hf_c4_images as recipe
from task_inputs import admit, gaps, validate_contract


HF = ROOT / "tasks/hf-model-inference"
C4 = ROOT / "tasks/reshard-c4-data"


def test_preinstalled_layer_is_deterministic_and_locked(tmp_path):
    data = b"fixture model"
    item = dict(cache_key="source", destination="/opt/asb-input/model", bytes=len(data),
                sha256=hashlib.sha256(data).hexdigest())
    assets = {"assets": [dict(item, url="unused")]}
    path = tmp_path / "source"
    path.write_bytes(data)
    packed = recipe.pack_inputs([item], assets, tmp_path)
    path.touch()
    assert recipe.pack_inputs([item], assets, tmp_path) == packed
    with tarfile.open(fileobj=io.BytesIO(packed)) as tar:
        assert tar.getnames() == ["opt/asb-input", "opt/asb-input/model"]
        model = tar.getmember("opt/asb-input/model")
        assert (model.mode, model.mtime) == (0o444, 0)
        assert tar.extractfile(model).read() == data
    for entries in [[item, item], [dict(item, destination="/app/model_cache/model")]]:
        with pytest.raises(ValueError, match="destination"):
            recipe.pack_inputs(entries, assets, tmp_path)
    path.write_bytes(data.upper())
    with pytest.raises(ValueError, match="SHA256"):
        recipe.pack_inputs([item], assets, tmp_path)


def test_terminal_tests_locked_without_runtime_model_upload(tmp_path):
    task = tmp_path / HF.name
    task.mkdir()
    for file in ("manifest.json", "assets.lock.json", "validator.json", "prompt.json", "verify.py"):
        shutil.copyfile(HF / file, task / file)
    cache = tmp_path / "public"
    manifest, rule, _, _ = validate_contract(task)
    execution = manifest["execution"]
    assert not execution["uploads"]
    assert {Path(i["destination"]).name for i in execution["static_inputs"]} == {
        "config.json", "tokenizer_config.json", "vocab.txt", "model.safetensors"}
    assert gaps(task, cache=cache) == ["test_outputs.py"]
    # Exercise the runner against a pinned fixture, independent of the public cache.
    tests = cache / rule["test_files"][0]
    tests.parent.mkdir(parents=True)
    names = ["test_model_downloaded", "test_flask_api_running", "test_sentiment_endpoint",
             "test_api_error_handling"]
    tests.write_text("".join(f"def {name}(): print('{name}')\n" for name in names))
    with pytest.raises(ValueError, match="untrusted verifier"):
        admit(task, "setup-prefix", cache)
    assets = read_json(task / "assets.lock.json")
    entry, = [a for a in assets["assets"] if a["cache_key"] == rule["test_files"][0]]
    entry["sha256"] = hashlib.sha256(tests.read_bytes()).hexdigest()
    write_json(task / "assets.lock.json", assets)
    contract = admit(task, "setup-prefix", cache)
    assert contract["uploads"] == [] and contract["verify"]["timeout"] == 900
    script = contract["verify"]["command"].replace("cd /app", "cd .").replace("/tests", "./tests")
    result = subprocess.run(["bash"], cwd=tmp_path, input=script, text=True, capture_output=True, check=True)
    assert result.stdout.splitlines() == names
    # The static asset must still be lock-checked even though sampling never uploads it.
    execution["static_inputs"][0]["bytes"] += 1
    write_json(task / "manifest.json", manifest)
    with pytest.raises(ValueError, match="unlocked"):
        admit(task, "setup-prefix", cache)


@pytest.fixture
def c4_sample(tmp_path):
    (tmp_path / "pyproject.toml").touch()
    data = tmp_path / "c4_sample"
    data.mkdir()
    files = {"a.jsonl": b"1\n2\n", "b.jsonl": b"300\n4\n"}
    for name, contents in files.items():
        (data / name).write_bytes(contents)
    sha = hashlib.sha256(b"".join(name.encode() + b"\0" + hashlib.sha256(contents).digest()
                                  for name, contents in files.items())).hexdigest()
    return runpy.run_path(str(C4 / "verify.py")), sha, files


@pytest.mark.parametrize("fault", [None, "copy_visible", "changed_input", "bad_content", "extra_file"])
def test_c4_oracle_checks_locked_input_and_uses_precompression_digests(c4_sample, tmp_path, monkeypatch, fault):
    verifier, sha, original = c4_sample
    source = tmp_path / "c4_sample"
    calls = []
    if fault == "changed_input":
        (source / "a.jsonl").write_bytes(b"7\n2\n")

    def run(args, *, cwd, check, timeout=None):
        assert cwd == tmp_path and check and "--offline" in args
        calls.append(args)
        if args[1] == "sync":
            return
        assert args[:3] == ["uv", "run", "--offline"] and timeout == 600
        output = args[-1]
        if args[3].name == "compress.py":
            work = args[4]
            assert work != source and not output.exists()
            assert (work / "a.jsonl").read_bytes() == b"300\n2\n"
            assert (work / "b.jsonl").read_bytes() == b"1\n4\n"
            if fault == "bad_content":
                (work / "b.jsonl").write_bytes(b"5\n4\n")
            shutil.copytree(source if fault == "copy_visible" else work, output)
        else:
            assert args[3].name == "decompress.py" and not calls[1][4].exists()
            if fault == "extra_file":
                (output / "extra").touch()

    monkeypatch.setattr(subprocess, "run", run)
    if fault:
        with pytest.raises(ValueError, match="C4"):
            verifier["verify"](tmp_path, sample_sha256=sha)
        if fault == "changed_input":
            assert not calls
    else:
        verifier["verify"](tmp_path, sample_sha256=sha)
        assert len(calls) == 3
        assert {p.name: p.read_bytes() for p in source.iterdir()} == original
    assert set(tmp_path.iterdir()) == {source, tmp_path / "pyproject.toml"}


def test_c4_uses_original_shard_limits(c4_sample, tmp_path):
    verifier, _, _ = c4_sample
    shards = tmp_path / "shards"
    shards.mkdir()
    for i in range(30):
        (shards / str(i)).touch()
    with (shards / "0").open("wb") as out:
        out.truncate(15 * 1024**2)
    verifier["check_shards"](shards)
    (shards / "31").mkdir()
    with pytest.raises(ValueError, match="30 entries"):
        verifier["check_shards"](shards)
    (shards / "31").rmdir()
    with (shards / "0").open("ab") as out:
        out.write(b"x")
    with pytest.raises(ValueError, match="oversized"):
        verifier["check_shards"](shards)


def test_clean_registry_preserves_historical_and_static_images(tmp_path, monkeypatch):
    """Rebuild both digests and avoid replacing either when the tags already exist."""
    task = tmp_path / "tasks" / "hf-model-inference"
    task.mkdir(parents=True)
    repo = "localhost:15000/pilot/" + task.name
    parent = dict(mediaType="oci", config=dict(mediaType="config"), layers=[dict(mediaType="layer")])
    cfg = dict(os="linux", architecture="amd64", history=[], rootfs={"diff_ids": ["base"]})
    config = recipe.encode(cfg)
    parent["config"]["digest"] = recipe.digest(config)
    parent_body = recipe.encode(parent)
    initial = recipe.digest(parent_body)
    manifests = {repo + "@" + initial: parent_body}
    blobs = {recipe.digest(config): config}
    inputs = [dict(destination="/opt/asb-input/model", cache_key="source", bytes=1,
                   sha256=hashlib.sha256(b"x").hexdigest())]
    (tmp_path / "source").write_bytes(b"x")
    assets = {"assets": [dict(inputs[0], url="unused")]}
    raw = recipe.pack_inputs(inputs, assets, tmp_path)
    packed = subprocess.check_output(["gzip", "-n", "-6"], input=raw)
    _, old = recipe.derive(parent, cfg, "diff", b"tools")
    _, new = recipe.derive(parent, cfg, recipe.digest(raw), packed, history="COPY locked inputs /opt/asb-input/")
    image = dict(reference=repo + "@" + recipe.digest(new), digest=recipe.digest(new))
    assets.update(image=image, image_recipe=dict(layer_digest=recipe.digest(b"tools"),
                  source_layer_digest=recipe.digest(packed), platform_manifest_digest=initial,
                  tools_image_digest=recipe.digest(old)))
    write_json(task / "assets.lock.json", assets)
    write_json(task / "manifest.json", dict(image=image, execution=dict(static_inputs=inputs),
               compatibility=dict(historical_image={})))
    check_output = subprocess.check_output
    uploads = []

    def reg(command, *, input=None):
        if command[0] == "gzip":
            return check_output(command, input=input)
        assert command[:3] == ["regctl", "--host", "reg=localhost:15000,tls=disabled"]
        kind, verb, name, *rest = command[3:]
        if kind == "tag":
            return "\n".join(tag.split(":")[-1] for tag in manifests if "@" not in tag).encode()
        if verb == "get":
            return manifests[name] if kind == "manifest" else blobs[rest[0]]
        assert verb == "put"
        if kind == "blob":
            assert recipe.digest(input) == rest[1]
            blobs[rest[1]] = input
        else:
            assert name not in manifests
            uploads.append(name)
            manifests[name] = input

    monkeypatch.setattr(recipe, "ROOT", tmp_path)
    monkeypatch.setattr(subprocess, "check_output", reg)
    for _ in range(2):
        recipe.prepare(task.name, "regctl", False, "diff", b"tools", tmp_path)
        assert [manifests[tag] for tag in uploads] == [old, new]
