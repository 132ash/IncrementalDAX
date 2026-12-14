"""Offline Terminal-Bench adaptation using the locked C4 sample, not shard 00009."""
import hashlib
import shutil
import subprocess
import tempfile
from pathlib import Path


# SHA256 over sorted basename, NUL, binary SHA256 triples from app/c4_sample
# in the locked image layer d837809709c4ab24652e7069517b82b566528575412b0edd946342816951d28c.
SAMPLE_SHA256 = "24832e9d1785a59044b5395d3d8f439ef50456f1ca6fefd9e67029dacef09ed7"


def test_input(sample, target, sample_sha256):
    """Mix records across neighboring files without changing total rows or bytes."""
    if sample.is_symlink() or not sample.is_dir():
        raise ValueError("missing C4 sample")
    target.mkdir()
    digest = hashlib.sha256()
    expected = {}
    paths = sorted(sample.iterdir())
    if not paths:
        raise ValueError("empty C4 sample")
    # Give each file the preceding file's first record. Keep the visible
    # working slice intact but make copying it an incorrect solution.
    previous = None
    for path in paths:
        if path.is_symlink() or not path.is_file():
            raise ValueError("invalid C4 sample entry")
        data = path.read_bytes()
        digest.update(path.name.encode() + b"\0" + hashlib.sha256(data).digest())
        head, newline, tail = data.partition(b"\n")
        if previous is None:
            with paths[-1].open("rb") as stream:
                previous = stream.readline()
        contents = previous + tail
        previous = head + newline
        (target / path.name).write_bytes(contents)
        expected[path.name] = hashlib.sha256(contents).digest()
    if digest.hexdigest() != sample_sha256:
        raise ValueError("C4 sample differs from locked image")
    return expected


def check_shards(root):
    if not root.is_dir() or root.is_symlink():
        raise ValueError("missing shard directory")
    for path in [root, *root.rglob("*")]:
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError("non-regular entry")
        if path.is_dir():
            if len(list(path.iterdir())) > 30:
                raise ValueError("more than 30 entries")
        elif path.stat().st_size > 15 * 1024**2:
            raise ValueError("oversized shard")


def verify(directory=Path("/app"), *, sample_sha256=SAMPLE_SHA256):
    if not (directory / "pyproject.toml").is_file():
        raise ValueError("missing pyproject.toml")
    with tempfile.TemporaryDirectory(dir=directory) as work:
        source, out = Path(work) / "input", Path(work) / "shards"
        expected = test_input(directory / "c4_sample", source, sample_sha256)
        subprocess.run(["uv", "sync", "--offline"], cwd=directory, check=True)
        run = ["uv", "run", "--offline"]
        subprocess.run(run + [directory / "compress.py", source, out], cwd=directory, check=True, timeout=600)
        check_shards(out)
        if source.exists():
            shutil.rmtree(source)
        subprocess.run(run + [directory / "decompress.py", out], cwd=directory, check=True, timeout=600)
        if out.is_symlink() or {p.name for p in out.iterdir()} != expected.keys():
            raise ValueError("C4 file set differs")
        for name, digest in expected.items():
            path = out / name
            if path.is_symlink() or not path.is_file() or hashlib.sha256(path.read_bytes()).digest() != digest:
                raise ValueError("C4 roundtrip differs")


if __name__ == "__main__":
    verify()
