"""C4 cut evidence. Also uploaded verbatim to the guest, so stdlib only.

The probe lives with the persistent shell across snapshots. Only bounded
layout counters and decisions leave it. File identity and timestamps are
local change detectors, never cross-VM identities or proof of shared pages.
"""
import hashlib
import os
from pathlib import Path
import re
import shlex
import stat


_LIMIT = 15 << 20
_APP = Path("/app")
_PACK = re.compile(
    r"""(?:^|[;&|])\s*(?:time\s+)?(?:[\w./-]+/)?python3?\s+(?:-\w+\s+)*"""
    r"""['"]?(?:/app/|\./)?compress\.py['"]?\s+['"]?(?:/app/|\./)?c4_sample/?['"]?\s""", re.M)


def empty_evidence():
    return dict(pack="none", shards=False, decoder=False, sample=False, restore=False, layout=None)


def _invocation(command):
    """Only a literal standalone CLI gives an unambiguous subprocess status."""
    text = command.replace("\\\n", "").strip()
    other = ("ambiguous" if _PACK.search(text.partition("<<")[0]) else None, None, False)
    if re.search(r'[;&|<>$\x60\n\\]', text):
        return other
    try:
        words = shlex.split(text)
    except ValueError:
        return other
    if words and words[0] in ("time", "command"):
        words.pop(0)
    if not words or words.pop(0) not in ("python", "python3", "/usr/bin/python3", "/usr/local/bin/python3"):
        return other
    while words and words[0] in ("-B", "-u", "-I"):
        words.pop(0)
    if not all(re.fullmatch(r"[\w./-]+", w) and ".." not in Path(w).parts for w in words):
        return other
    paths = [_APP / w for w in words]
    relative = any(not w.startswith("/") for w in words)
    if len(paths) == 3 and paths[0] == _APP / "compress.py":
        return ("pack" if paths[1] == _APP / "c4_sample" else "fixture"), paths[2], relative
    if len(paths) == 2 and paths[0] == _APP / "decompress.py":
        return "decode", paths[1], relative
    return other


def _work_output(destination):
    return _APP in destination.parents and (_APP / "c4_sample") not in (destination, *destination.parents)


def _script(path):
    try:
        s = path.lstat()
        if stat.S_ISREG(s.st_mode) and s.st_size:
            return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns
    except OSError:
        pass


def _layout(path, device):
    """Reject unsupported layouts without opening a single file for reading."""
    if path.parent.resolve(strict=True) != path.parent:
        return None
    metrics = dict(files=0, bytes=0, max_entries=0, max_bytes=0)
    pending = [path]
    version = hashlib.sha256()
    while pending:
        item = pending.pop()
        s = item.lstat()
        if s.st_dev != device:
            return None
        version.update(os.fsencode(item))
        version.update(str((s.st_ino, s.st_size, s.st_ctime_ns, s.st_mtime_ns)).encode())
        if stat.S_ISDIR(s.st_mode):
            children = []
            with os.scandir(item) as entries:
                for child in entries:
                    if len(children) == 30:
                        return None
                    children.append(item / child.name)
            if not children:
                return None
            metrics["max_entries"] = max(metrics["max_entries"], len(children))
            pending.extend(sorted(children))
        elif item != path and stat.S_ISREG(s.st_mode) and s.st_size <= _LIMIT and s.st_nlink == 1:
            metrics["files"] += 1
            metrics["bytes"] += s.st_size
            metrics["max_bytes"] = max(metrics["max_bytes"], s.st_size)
        else:
            return None
    if metrics["bytes"]:
        return metrics, version.digest()


class ShardProbe:
    """Bracket the existing TOOL RPC. No new shell command or control request."""
    def __init__(self, root="/app", *, watch=False):
        self.root = Path(root)
        self.device = self.root.stat().st_dev
        self.watch = watch
        self.previous = None
        self.generation = 0
        self.output = self.version = None
        self.fixtures = set()

    def _local(self, destination):
        # The work tree sits on the sealed root. Exclude input, tmpfs, checker
        # directories and aliases through symlinked parents.
        if not _work_output(destination):
            return None
        local = self.root / destination.relative_to(_APP)
        if local.parent.resolve(strict=True) == local.parent:
            return local

    def before(self, command, cwd):
        self.evidence = empty_evidence()
        self.decoder = _script(self.root / "decompress.py")
        kind, destination, relative = _invocation(command)
        self.new = self.trial = None
        if kind == "ambiguous":
            self.evidence["pack"] = "ambiguous"
        elif destination is not None:
            try:
                path = None if relative and cwd != str(self.root) else self._local(destination)
                if kind == "pack":
                    if (path is None or not _script(self.root / "compress.py")
                            or not stat.S_ISDIR((self.root / "c4_sample").lstat().st_mode)):
                        self.evidence["pack"] = "unsafe"
                    elif os.path.lexists(path):
                        self.evidence["pack"] = "exists"
                    elif self.output is not None:
                        self.evidence["pack"] = "repack"
                    else:
                        self.new = path
                elif kind == "fixture":
                    if path and not os.path.lexists(path):
                        self.trial = path
                elif path and self.decoder and stat.S_ISDIR(path.lstat().st_mode):
                    if path == self.output:
                        self.evidence["restore"] = True
                    elif path in self.fixtures:
                        self.evidence["sample"] = True
            except (OSError, RuntimeError):
                if kind == "pack":
                    self.evidence["pack"] = "unsafe"

    def after(self, result):
        evidence = self.evidence
        stable = bool(result.get("shell_state_id"))
        decoder = _script(self.root / "decompress.py")
        evidence["decoder"] = bool(stable and decoder and decoder != self.decoder)
        if self.trial and stable and not result["exit_code"]:
            self.fixtures.add(self.trial)
        if self.new:
            evidence["pack"] = "failed" if result["exit_code"] else "invalid"
            if stable and not result["exit_code"]:
                try:
                    measured = _layout(self.new, self.device)
                except (OSError, RuntimeError):
                    measured = None
                if measured:
                    evidence["pack"] = "ok"
                    evidence["layout"], self.version = measured
                    self.output = self.new
        elif self.version:
            # Once invalidated, a new file at the same path cannot regain P0.
            try:
                measured = stable and not evidence["restore"] and _layout(self.output, self.device)
            except (OSError, RuntimeError):
                measured = None
            if not measured or measured[1] != self.version:
                self.version = None
        evidence["shards"] = self.version is not None
        if self.watch:
            # The registered working directory is observable even for compound
            # commands. No inference about which program ran or succeeded.
            try:
                observed = _layout(self.root / "shards", self.device)
            except (OSError, RuntimeError):
                observed = None
            version = observed[1] if observed else None
            if version and version != self.previous:
                self.generation += 1
            self.previous = version
            evidence["observed"] = dict(generation=self.generation, **observed[0]) if observed else None
        return evidence


def _check(ok):
    if not ok:
        raise ValueError("invalid C4 frontier evidence")


def _status(op):
    return op["status"] if "status" in op else op["feedback"]["exit_code"]


def validate(op):
    """Validate the stable metadata carried by a private or frozen TOOL."""
    evidence = op.get("c4_frontier")
    _check(isinstance(evidence, dict) and evidence.keys() - {"observed"} == empty_evidence().keys())
    seen = evidence.get("observed")
    if seen is not None:
        _check(isinstance(seen, dict) and seen.keys() == {"generation", "files", "bytes", "max_entries", "max_bytes"})
        _check(all(type(v) is int and v > 0 for v in seen.values()))
        _check(seen["max_entries"] <= min(30, seen["files"]) and seen["max_bytes"] <= _LIMIT
               and seen["max_bytes"] <= seen["bytes"] <= seen["files"] * seen["max_bytes"])
    if "feedback" in op:
        _check(op["feedback"].get("c4_frontier") == evidence)
    _check(all(type(evidence[key]) is bool for key in ("shards", "decoder", "sample", "restore")))
    kind, destination, _ = _invocation(op["command"])
    pack, layout = evidence["pack"], evidence["layout"]
    if kind == "pack":
        _check(pack in ("ok", "failed", "invalid", "exists", "unsafe", "repack"))
        if pack in ("ok", "invalid", "failed"):
            _check((pack == "failed") == (_status(op) != 0))
    else:
        _check(pack == ("ambiguous" if kind == "ambiguous" else "none"))
    if pack == "ok":
        _check(_work_output(destination))
        _check(evidence["shards"] and isinstance(layout, dict) and
               layout.keys() == {"files", "bytes", "max_entries", "max_bytes"})
        _check(all(type(v) is int and v > 0 for v in layout.values()))
        _check(layout["max_entries"] <= min(30, layout["files"]) and layout["max_bytes"] <= _LIMIT and
               layout["max_bytes"] <= layout["bytes"] <= layout["files"] * layout["max_bytes"])
    else:
        _check(layout is None)
    if evidence["restore"] or evidence["sample"]:
        _check(kind == "decode" and _work_output(destination) and
               not (evidence["restore"] and (evidence["sample"] or evidence["shards"])))
    return kind, destination


def validate_path(ops):
    """Validate the full root-to-node chain, including inherited P0."""
    output, retained, fixtures = None, False, set()
    generation, previous = 0, None
    for op in ops:
        if op["kind"] != "TOOL":
            continue
        kind, destination = validate(op)
        evidence = op["c4_frontier"]
        observed = evidence.get("observed")
        if observed:
            if observed != previous:
                generation += 1
            _check(observed["generation"] == generation)
        previous = observed
        if kind == "fixture" and _status(op) == 0:
            fixtures.add(destination)
        if evidence["pack"] == "ok":
            _check(output is None)
            output = destination
        elif evidence["shards"]:
            _check(retained)
        if evidence["restore"]:
            _check(destination == output)
        elif evidence["sample"]:
            _check(destination in fixtures and destination != output)
        retained = evidence["shards"]


def event_for(op):
    data = op["c4_frontier"]
    if data["pack"] == "ok":
        return "P0"
    if data["restore"]:
        return "restore"
    if data["shards"] and (data["sample"] or data["decoder"] and _status(op) == 0):
        return "P1"
