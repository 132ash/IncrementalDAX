"""Diagnostic only. Copy sealed radix metadata, never link or read a body."""
import json
import shutil
import stat
from pathlib import Path
from uuid import UUID

from .events import canonical, check


class SourceTrace:
    def __init__(self, out):
        self.out = out
        self.out.mkdir(mode=0o700)
        self.nodes = {}
        self.links = {}

    def capture(self, directory, capture):
        root = json.loads((directory / "root.json").read_bytes())
        check(root["version"] == 1 and root.get("protected_prefix", True),
              "expected an immutable base in slot zero")
        bindings = {(r["kind"], r["slot"]): r["identity"] for r in capture["bindings"]}
        for kind, table in enumerate(("sources", "nodes")):
            for slot, row in enumerate(root[table]):
                if not row:
                    continue
                path = Path(row.pop("path"))
                device, inode = bindings[kind, slot]
                check(path == directory / f"source-{device}-{inode}", "foreign source path")
                info = path.lstat()
                check(stat.S_ISREG(info.st_mode) and not info.st_mode & 0o222
                      and info.st_size == row["bytes"] and (info.st_dev, info.st_ino) == (device, inode),
                      "changed source in sealed root")
                row.update(identity=[device, inode], allocated=info.st_blocks * 512)
                if kind == 1:
                    key = str(UUID(row["generation"]))
                    check(key == row["generation"], "invalid index generation")
                    if key not in self.nodes:
                        # A copy in the private diagnostic directory cannot extend the
                        # lifetime of the original inode across a release.
                        with path.open("rb") as src, (self.out / (key + ".nodes")).open("xb") as dst:
                            shutil.copyfileobj(src, dst)
                        self.nodes[key] = row["identity"]
                    check(self.nodes[key] == row["identity"], "reused index generation")
                elif slot:
                    self.links[path] = (device, inode, row["generation"])
        return root

    def linked(self):
        """Check only previously published names. Missing links do not prove GC."""
        present = {}
        for path, identity in list(self.links.items()):
            try:
                info = path.lstat()
            except FileNotFoundError:
                del self.links[path]
                continue
            check(identity[:2] == (info.st_dev, info.st_ino), "published name changed inode")
            present[identity] = dict(identity=identity[:2], generation=identity[2],
                                     links=info.st_nlink, allocated=info.st_blocks * 512)
        return list(present.values())

    def before(self, engine, saves):
        self.wave = dict(
            saved={k: self.capture(engine.bundle(k), engine.saves[k]["dax"]["capture"]) for k in saves},
            before=self.linked(), before_ns=engine.now(),
        )

    def after(self, engine):
        self.wave.update(held=sorted(engine.handles), after=self.linked(), after_ns=engine.now(),
                         graph=engine.graph["digest"])
        with (self.out / "waves.jsonl").open("ab") as stream:
            stream.write(canonical(self.wave) + b"\n")
