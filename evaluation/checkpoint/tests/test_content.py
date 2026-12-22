"""Offline checks for sealed page fingerprints and logical file tails."""
from hashlib import sha256
from types import SimpleNamespace

import pytest

from evaluation.checkpoint.content import PAGE, fingerprint, tails


def source(path):
    info = path.stat()
    return {"identity": [info.st_dev, info.st_ino], "bytes": info.st_size}


def test_fingerprint_spans_a_full_batch_and_one_page(tmp_path):
    body, output = tmp_path / "body", tmp_path / "body.sha256"
    pages = [i.to_bytes(2, "little").ljust(PAGE, b"x") for i in range(257)]
    body.write_bytes(b"".join(pages))
    body.chmod(0o400)
    expected = b"".join(sha256(page).digest() for page in pages)
    with body.open("rb") as f:
        receipt = fingerprint(f.fileno(), source(body), output)
    assert output.read_bytes() == expected
    assert receipt == {"file": output.name, "sha256": sha256(expected).hexdigest()}


def test_fingerprint_rejects_writable_backing_even_with_read_only_fd(tmp_path):
    body, output = tmp_path / "body", tmp_path / "body.sha256"
    body.write_bytes(bytes(PAGE))
    body.chmod(0o600)
    with body.open("rb") as f, pytest.raises(ValueError, match="invalid sealed source"):
        fingerprint(f.fileno(), source(body), output)
    assert not output.exists()


def test_tails_respect_eof_and_sparse_extents():
    blocks = {21: b"abc".ljust(PAGE, b"x")}
    root = SimpleNamespace(block=blocks.__getitem__)
    files = [
        [1, 1, 2 * PAGE + 3, [[1, 2, 20]]],
        [2, 1, PAGE + 5, [[0, 1, 30]]],
        [3, 1, PAGE, [[0, 1, 40]]],
    ]
    assert list(tails(root, files)) == [sha256(b"abc").digest(), sha256(bytes(5)).digest()]
