"""Offline content diagnosis at the existing post-exit barrier, never a cost run."""
from contextlib import closing
from hashlib import sha256
import json
import os

from evaluation.workloads.runner.events import check
from .lifecycle import LayoutTrace
from .probes.sources import PAGE, SourceRoot


def fingerprint(fd, source, path):
    """One SHA-256 per aligned physical page. Never export file data."""
    info = os.fstat(fd)
    size = source["bytes"]
    check([info.st_dev, info.st_ino] == source["identity"] and info.st_size == size
          and size % PAGE == 0 and not info.st_mode & 0o222, "invalid sealed source")
    receipt = sha256()
    batch = PAGE * 256
    with path.open("xb") as stream:
        for pos in range(0, size, batch):
            length = min(batch, size - pos)
            data = memoryview(os.pread(fd, length, pos))
            check(len(data) == length, "short sealed source read")
            hashes = b"".join(sha256(data[i:i+PAGE]).digest() for i in range(0, length, PAGE))
            receipt.update(hashes)
            stream.write(hashes)
    return dict(file=path.name, sha256=receipt.hexdigest())


def tails(root, files):
    """Include the logical tail in file equality, never bytes past EOF."""
    for _, _, size, extents in files:
        last, rem = divmod(size, PAGE)
        if not last or not rem:
            continue
        tail = bytes(rem)
        for start, count, block in extents:
            if start <= last < start + count:
                tail = root.block(block + last - start)[:rem]
                break
        yield sha256(tail).digest()


class ContentTrace(LayoutTrace):
    def __init__(self, out):
        super().__init__(out)
        self.seen = {}

    def before(self, engine, saves):
        super().before(engine, saves)
        for name, saved in self.wave["saved"].items():
            bindings = engine.saves[name]["dax"]["capture"]["bindings"]
            with closing(SourceRoot(engine.bundle(name), bindings)) as root:
                for slot, src in enumerate(saved["sources"]):
                    if not src:
                        continue
                    key = (*src["identity"], src["generation"], src["bytes"])
                    if key not in self.seen:
                        path = self.out / f"body-{len(self.seen)}.sha256"
                        self.seen[key] = fingerprint(root.fd["sources", slot], src, path)
                    src["fingerprints"] = self.seen[key]
                files = json.loads((self.out / (name + ".ext4")).read_bytes())["files"]
                data = b"".join(tails(root, files))
                with (self.out / (name + ".tails")).open("xb") as stream:
                    stream.write(data)
                saved["tails_sha256"] = sha256(data).hexdigest()
        self.wave["before_ns"] = engine.now()
