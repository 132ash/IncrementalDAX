"""Identify a sealed logical file without opening paths in the live guest."""
from hashlib import sha256
import os
from struct import unpack_from

from evaluation.checkpoint.probes.sources import PAGE, SourceRoot, integer
from evaluation.checkpoint.probes.stream import read_at
from evaluation.workloads.runner.events import check
from evaluation.checkpoint.rollout.streams import layout


class Published(SourceRoot):
    """Inspect immutable ext4 directory entries only after every VM has exited."""

    def inode_record(self, number):
        group, index = divmod(number - 1, self.ipg)
        block, off = divmod(group * self.dsize, PAGE)
        desc = self.block(1 + block)[off:off + self.dsize]
        table = integer(desc, 8) | (integer(desc, 40) << 32)
        block, off = divmod(index * self.isize, PAGE)
        return self.block(table + block)[off:off + self.isize]

    def names(self, numbers, parents=None):
        # Exclude aliases. A link or a hidden directory entry cannot identify
        # a unique path in another run. Unsupported directories give no match.
        missing = {n for n in numbers if integer(self.inode_record(n), 26, 2) == 1}
        names = {}
        dirs = [(2, b"", None)]
        seen = set()
        while dirs and missing:
            parent, prefix, ancestor = dirs.pop()
            check(parent not in seen, "repeated ext4 directory")
            seen.add(parent)
            row = self.inode_record(parent)
            flags = integer(row, 32)
            if (integer(row, 0, 2) >> 12 != 4 or not flags & 0x80000
                    or flags & (0x800 | 0x10000000)):
                continue
            # Hash directory ancestry during the existing sealed-tree walk.
            # No file names or extra page reads are needed for offline attribution.
            directory = sha256(prefix).hexdigest()
            if parents is not None:
                parents[directory] = ancestor
            for _, count, block in self.extents(row[40:100], 6):
                for index in range(block, block + count):
                    data, pos = self.block(index), 0
                    while pos < PAGE:
                        ino, size, length, kind = unpack_from("<IHBB", data, pos)
                        check(8 + length <= size <= PAGE - pos and size % 4 == 0,
                              "invalid sealed directory entry")
                        name = data[pos + 8:pos + 8 + length]
                        pos += size
                        if not ino or name in (b".", b".."):
                            continue
                        check(name and b"/" not in name and b"\0" not in name, "invalid ext4 name")
                        if kind == 2:
                            dirs.append((ino, prefix + b"/" + name, directory))
                        elif kind == 1 and ino in missing:
                            names[ino] = sha256(prefix + b"/" + name).hexdigest()
                            if parents is not None:
                                parents[names[ino]] = directory
                            missing.remove(ino)
        return names

    def retained(self, previous, names):
        # Revalidate every inherited coordinate. Even when the source file
        # survives, compaction or a different directory entry can break lineage.
        retained = []
        for ino, gen, path, runs in previous:
            if names.get(ino) != path:
                continue
            valid = []
            for start, count, dev, inode, pos in runs:
                for idx in range(start, start + count):
                    src = self.resolve((ino, gen, idx))
                    if not src or src[:3] != (dev, inode, pos + (idx - start) * PAGE):
                        continue
                    if valid and valid[-1][0] + valid[-1][1] == idx and idx > start:
                        valid[-1][1] += 1
                    else:
                        valid.append([idx, 1, *src[:3]])
            if valid:
                retained.append([ino, gen, path, valid])
        return retained

    def versions(self, events, meta, previous=()):
        files = layout(self, events, meta)
        parents = {}
        names = self.names({ino for ino, gen, size, runs in files if runs} |
                           {ino for ino, gen, path, runs in previous}, parents)
        by_id = {}
        for slot, binding in self.bindings.items():
            fd = self.fd["sources", slot]
            stat = os.fstat(fd)
            check([stat.st_dev, stat.st_ino] == binding["identity"], "changed source identity")
            by_id[stat.st_dev, stat.st_ino] = fd
        # The digest authenticates exactly the full incremental pages, their
        # logical offsets and file size. No file bytes or paths are exported.
        versions = []
        for ino, gen, size, runs in files:
            if not runs or ino not in names:
                continue
            digest = sha256(size.to_bytes(8, "little"))
            for start, count, dev, inode, pos in runs:
                fd = by_id[dev, inode]
                for n in range(0, count, 256):
                    chunk = read_at(fd, pos + n * PAGE, min(count - n, 256) * PAGE)
                    for delta in range(0, len(chunk), PAGE):
                        digest.update((start + n + delta // PAGE).to_bytes(8, "little"))
                        digest.update(memoryview(chunk)[delta:delta + PAGE])
            versions.append([ino, gen, names[ino], digest.hexdigest()])
        # Retain only ancestry for the files contributing new versions at this cut.
        lineage = {}
        for _, _, path, _ in versions:
            while path is not None and path not in lineage:
                lineage[path] = parents[path]
                path = parents[path]
        return dict(files=files, versions=versions, carried=self.retained(previous, names),
                    path_parents=lineage)


def lineage(previous):
    if not previous:
        return []
    paths = {(ino, gen): path for ino, gen, path, digest in previous["versions"]}
    return previous["carried"] + [[ino, gen, paths[ino, gen], runs]
                                  for ino, gen, size, runs in previous["files"] if (ino, gen) in paths]
