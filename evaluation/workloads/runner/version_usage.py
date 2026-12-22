"""Lightweight version-build observations. Never open payloads or walk the service tree."""
from pathlib import Path
import stat

from .events import check


def end_io(path):
    """One interval per VMM, including unsaved readers, independent of inherited guest counters."""
    from page_chain_audit import control
    vm, = [v for v in path.b.vm_evidence if v["sandbox_id"] == path.vm]
    check(path.b.session.binding.owned(vm["pid"]), "retiring unowned VMM")
    disk = Path("/sys/block") / Path(vm["device"]).name
    seq = path.b.root_io(path.sid)["diskseq"]
    dev = control(Path("/proc", str(vm["pid"]), "cwd/idax.sock"), {"op": "block-discard"})
    stats = list(map(int, (disk / "stat").read_text().split()))
    check(seq == path.b.root_io(path.sid)["diskseq"], "reused storage device")
    return dict(vmm=dev, diskseq=seq, discards=stats[11], sectors=stats[13],
                limit=int((disk / "queue/discard_max_bytes").read_text()))


class VersionUsage:
    """Count published names by inode. Full descriptor and map audit stays diagnostic."""

    def __init__(self):
        self.names = {}
        self.waves = []

    def sample(self, engine, phase):
        seen, links = {}, 0
        for path, (role, expected) in list(self.names.items()):
            try:
                info = path.lstat()
            except FileNotFoundError:
                check(role != "ram", "RAM layer lost before independent verification")
                del self.names[path]
                continue
            inode = (info.st_dev, info.st_ino)
            check(stat.S_ISREG(info.st_mode) and (expected is None or inode == expected),
                  "published file changed identity")
            self.names[path] = (role, inode)
            item = role, info.st_blocks * 512, info.st_nlink
            check(seen.setdefault(inode, item) == item, "unstable publication")
            links += 1
        result = dict(body=0, index=0, ram=0, hints=0)
        for role, size, _ in seen.values():
            result[role] += size
        directory = engine.backend.session.profile["env"].get("IDAX_COMPACT_REUSE_DIR")
        if directory:
            result["hints"] = sum(p.lstat().st_blocks * 512 for p in Path(directory).glob("*.moves"))
        self.waves[-1][phase] = dict(result, at_ns=engine.now(), held=sorted(engine.handles),
                                     other_links=sum(n for _, _, n in seen.values()) - links)

    def before(self, engine, saves):
        self.waves.append({})
        for name in saves:
            bundle = engine.bundle(name)
            event = engine.saves[name]
            for item in event["dax"]["capture"]["bindings"]:
                if item["slot"]:
                    pair = tuple(item["identity"])
                    path = bundle / "source-{}-{}".format(*pair)
                    self.names[path] = ("index" if item["kind"] else "body", pair)
            for layer in event["ram_layers"]:
                leaf = layer["digest"].replace(":", "_") + ".overlaybd.commit"
                check(Path(leaf).name == leaf, "invalid managed layer")
                path = bundle.parents[2] / "managed-layers" / leaf
                self.names.setdefault(path, ("ram", None))
        self.sample(engine, "before")

    def after(self, engine):
        self.sample(engine, "after")
