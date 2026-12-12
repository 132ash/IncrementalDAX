"""Byte-exact local C4 check. No network, synthetic data, or hidden shard."""
import filecmp
import subprocess
import tempfile
from pathlib import Path


def inventory(root, *, shards=False):
    result = {}
    for path in [root, *root.rglob("*")]:
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError("non-regular entry")
        if path.is_dir():
            if shards and len(list(path.iterdir())) > 30:
                raise ValueError("more than 30 entries")
            result[path.relative_to(root)] = None
        else:
            size = path.stat().st_size
            if shards and size > 15 * 1024**2:
                raise ValueError("oversized shard")
            result[path.relative_to(root)] = size
    return result


def verify(directory=Path("/app"), *, files=9898):
    source = directory / "c4_sample"
    original = inventory(source)
    if sum(size is not None for size in original.values()) != files:
        raise ValueError("unexpected C4 input")
    if not (directory / "pyproject.toml").is_file():
        raise ValueError("missing pyproject.toml")
    prefix = ["uv", "run", "--offline", "--no-sync", "python"]
    with tempfile.TemporaryDirectory(dir=directory) as work:
        out = Path(work) / "shards"
        subprocess.run(["uv", "sync", "--offline"], cwd=directory, check=True)
        subprocess.run(prefix + ["compress.py", source, out], cwd=directory, check=True)
        inventory(out, shards=True)
        subprocess.run(prefix + ["decompress.py", out], cwd=directory, check=True)
        if inventory(out) != original or any(
            size is not None and not filecmp.cmp(source / path, out / path, shallow=False)
            for path, size in original.items()
        ):
            raise ValueError("C4 roundtrip differs")


if __name__ == "__main__":
    verify()
