"""Host authority and address allocation; independent of guest filesystem code.

Only verified manifests from the Rust exporter enter this trusted control plane.
QMP is privileged. Guests never supply paths or descriptors to it.
"""
import fcntl
import os
from pathlib import Path
import stat

PAGE = 4096
CAPACITY = 256 << 20
MAX_BINDINGS = 1024


def require(condition, message):
    if not condition:
        raise ValueError(message)


def validate(manifest):
    require(manifest["version"] == 1 and manifest["generation"] > 0, "manifest version/generation")
    require(0 < manifest["length"] <= CAPACITY and manifest["length"] % PAGE == 0, "view size")
    end = 0
    for e in manifest["extents"]:
        require((e["logical"] >= end if manifest.get("delta") else e["logical"] == end)
                and e["logical"] % PAGE == 0 and e["length"] > 0, "view coverage")
        require((e["file_offset"] | e["length"] | e["page"]["offset"]) % PAGE == 0, "alignment")
        require(e["page"]["layer"] > 0 and e["file_offset"] >= 0, "layer/range")
        end = e["logical"] + e["length"]
        require(end <= manifest["length"], "view overflow")
    require(manifest.get("delta") or end == manifest["length"], "incomplete view")


class BindingManager:
    def __init__(self, qmp):
        self.qmp = qmp
        records = qmp.execute("x-query-idax", {"include-retired": True})
        self.bindings = [b for b in records if b["ready"]]
        self.generations = {b["index"]: b["generation"] for b in records}

    def _allocate(self, length):
        start = 0
        for b in sorted(self.bindings, key=lambda b: b["offset"]):
            if start + length <= b["offset"]:
                break
            start = b["offset"] + b["length"]
        require(start + length <= CAPACITY, "DAX address capacity exhausted")
        used = {b["index"] for b in self.bindings}
        index = next((n for n in range(MAX_BINDINGS) if n not in used), None)
        require(index is not None, "binding record capacity exhausted")
        return index, start

    def bind(self, manifest, extent, file_offset=None, length=None):
        """Bind only a complete-page subset of an authorized manifest extent."""
        validate(manifest)
        require(extent in manifest["extents"], "unauthorized extent")
        off = extent["file_offset"] if file_offset is None else file_offset
        size = extent["length"] if length is None else length
        require(size > 0 and (off | size) % PAGE == 0, "binding alignment")
        require(off >= extent["file_offset"] and
                off + size <= extent["file_offset"] + extent["length"], "unauthorized range")
        for b in self.bindings:
            if (b["device"], b["inode"], b["layer"]) == (
                    extent["device"], extent["inode"], extent["page"]["layer"]):
                if b["file-offset"] <= off and off + size <= b["file-offset"] + b["length"]:
                    return b, b["offset"] + off - b["file-offset"]
        index, offset = self._allocate(size)
        generation = self.generations.get(index, 0) + 1
        root = Path(manifest["catalog"])
        with (root / "lifecycle.lock").open("a+") as transaction:
            fcntl.flock(transaction, fcntl.LOCK_SH)
            with (root / "leases" / str(extent["page"]["layer"])).open("a+") as lease:
                fcntl.flock(lease, fcntl.LOCK_SH)
                with open(extent["path"], "rb") as source:
                    st = os.fstat(source.fileno())
                    require(stat.S_ISREG(st.st_mode) and st.st_mode & 0o222 == 0, "mutable file")
                    require((st.st_dev, st.st_ino) == (extent["device"], extent["inode"]),
                            "backing object replaced")
                    require(off + size <= st.st_size, "binding exceeds file")
                    self.qmp.execute("getfd", {"fdname": "idax-source"}, source.fileno())
                    try:
                        self.qmp.execute("getfd", {"fdname": "idax-lease"}, lease.fileno())
                    except Exception:
                        self.qmp.execute("closefd", {"fdname": "idax-source"})
                        raise
                    self.qmp.execute("x-idax-bind", {
                        "index": index, "generation": generation,
                        "layer": extent["page"]["layer"], "offset": offset, "length": size,
                        "file-offset": off, "fdname": "idax-source", "lease-fdname": "idax-lease",
                    })
        self.generations[index] = generation
        self.bindings = self.qmp.execute("x-query-idax")
        b = next(b for b in self.bindings if b["index"] == index)
        return b, offset

    def publish(self, manifest):
        validate(manifest)
        before = {b["index"] for b in self.bindings}
        extents = []
        try:
            for e in manifest["extents"]:
                b, offset = self.bind(manifest, e)
                extents.append({"logical": e["logical"], "offset": offset,
                                "length": e["length"], "binding": b["index"],
                                "generation": b["generation"]})
        except Exception:
            # No guest view has received these addresses yet.
            for b in list(self.bindings):
                if b["index"] not in before:
                    self.unbind(b)
            raise
        return {"length": manifest["length"], "generation": manifest["generation"],
                "extents": extents}

    def unbind(self, binding):
        self.qmp.execute("x-idax-unbind", {"index": binding["index"],
                                          "generation": binding["generation"]})
        self.bindings = self.qmp.execute("x-query-idax")

    def restore(self, layout, manifests):
        """Rebuild a stopped new VMM's recorded addresses before guest execution.

        Every record must be covered by an authorized immutable extent. JSON
        readiness alone is insufficient: query and acknowledge each real bind.
        """
        for manifest in manifests:
            validate(manifest)
        for b in layout:
            candidates = [(m, e) for m in manifests for e in m['extents']
                          if (e['device'], e['inode'], e['page']['layer']) ==
                             (b['device'], b['inode'], b['layer']) and
                          e['file_offset'] <= b['file-offset'] and
                          b['file-offset'] + b['length'] <= e['file_offset'] + e['length']]
            require(candidates, 'restore layout has no authorized object/range')
            manifest, extent = candidates[0]
            root = Path(manifest['catalog'])
            with (root / 'lifecycle.lock').open('a+') as lock:
                fcntl.flock(lock, fcntl.LOCK_SH)
                with (root / 'leases' / str(b['layer'])).open('a+') as lease:
                    fcntl.flock(lease, fcntl.LOCK_SH)
                    with open(extent['path'], 'rb') as source:
                        st = os.fstat(source.fileno())
                        require((st.st_dev, st.st_ino) == (b['device'], b['inode']) and
                                st.st_mode & 0o222 == 0, 'restore object changed')
                        self.qmp.execute('getfd', {'fdname': 'restore-source'}, source.fileno())
                        try:
                            self.qmp.execute('getfd', {'fdname': 'restore-lease'}, lease.fileno())
                        except Exception:
                            self.qmp.execute('closefd', {'fdname': 'restore-source'})
                            raise
                        self.qmp.execute('x-idax-bind', {'index': b['index'], 'generation': b['generation'],
                            'layer': b['layer'], 'offset': b['offset'], 'length': b['length'],
                            'file-offset': b['file-offset'], 'fdname': 'restore-source',
                            'lease-fdname': 'restore-lease'})
        self.bindings = self.qmp.execute('x-query-idax')
        self.generations = {b['index']: b['generation'] for b in self.bindings}
        for b in layout:
            actual = next(a for a in self.bindings if a['index'] == b['index'])
            require(actual['ready'] and all(actual[k] == b[k] for k in
                    ('generation', 'layer', 'device', 'inode', 'file-offset', 'offset', 'length')),
                    'restore binding not acknowledged')
