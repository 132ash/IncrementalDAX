"""Two independent solutions, each handed to a publisher and an in-place restore check."""
import re

from evaluation.workloads.runner.events import check
from evaluation.workloads.tasks.c4.reference import _command

SETUP = "pwd && python3 -V && test -d c4_sample && test ! -e shards"
SUBMIT = "test -f compress.py && test -f decompress.py && test -d shards && sha256sum compress.py decompress.py"
PUBLISH = _command("""
root = Path('shards')
assert root.is_dir() and not root.is_symlink()
rows = []
for item in [root, *sorted(root.rglob('*'))]:
    assert not item.is_symlink()
    if item.is_dir():
        assert len(list(item.iterdir())) <= 30
        continue
    assert item.is_file() and item.stat().st_size <= 15*2**20
    data = item.read_bytes()
    rows.append([str(item.relative_to(root)), len(data), sha256(data).hexdigest()])
assert rows
with open('delivery.json', 'x') as f:
    json.dump(rows, f, separators=(',', ':'))
print(len(rows), sum(r[1] for r in rows))
""")
CHECK_DELIVERY = _command("""
root = Path('shards')
rows = json.loads(Path('delivery.json').read_bytes())
files = sorted(p for p in root.rglob('*') if p.is_file())
assert rows and len(rows) == len(files)
for p, (name, length, digest) in zip(files, rows):
    assert root / name == p and p.stat().st_size == length and len(digest) == 64
print('manifest OK')
""")
RESTORE = "test ! -e delivery.json && python3 /app/decompress.py /app/shards"
CHECK_RESTORED = _command(r"""
assert not Path('delivery.json').exists()
root = Path('shards')
assert root.is_dir() and not root.is_symlink()
paths = sorted(root.iterdir())
assert len(paths) == 9898
digest, total = sha256(), 0
for p in paths:
    assert p.is_file() and not p.is_symlink()
    data = p.read_bytes()
    digest.update(p.name.encode() + b'\0' + sha256(data).digest())
    total += len(data)
print(len(paths), total, digest.hexdigest())
assert digest.hexdigest() == '24832e9d1785a59044b5395d3d8f439ef50456f1ca6fefd9e67029dacef09ed7'
""")


def feedback(view, command):
    """Only the parent directory mtime in the initial ls changes on every boot."""
    if command != "pwd\nls -la | head -35\ndu -sh c4_sample\ndf -h .\npython3 --version" or view["stdout_truncated"]:
        return view
    listing = re.sub(r"(?m)^(drwxr-xr-x +[0-9]+ root root +4096 )"
                     r"[A-Z][a-z]{2} +[0-9]{1,2} [0-9]{2}:[0-9]{2}( \.\.)$", r"\1<boot-time>\2", view["stdout"])
    return dict(view, stdout=listing)


def jobs(name):
    if name.endswith("-publish"):
        return [("TOOL", PUBLISH), ("ARTIFACT", "sha256sum delivery.json"), ("VERIFY", CHECK_DELIVERY)]
    check(name.endswith("-restore"), "unknown delivery action")
    return [("TOOL", RESTORE), ("ARTIFACT", "sha256sum compress.py decompress.py"), ("VERIFY", CHECK_RESTORED)]


def audit(graph):
    check(graph["origin"] == "codex-session" and graph["task"] == "c4" and graph["capacity"] == 4,
          "wrong C4 session")
    branches = ["alpha", "beta"]
    layout = [[("setup", None, "setup")], [(b, "setup", b) for b in branches],
              [(b + "-" + kind, b, None) for b in branches for kind in ("publish", "restore")]]
    for wave, expected, release in zip(graph["waves"], layout, [[], ["setup"], branches], strict=True):
        paths = wave["paths"]
        check([(p["id"], p["parent"], p["save"]) for p in paths] == expected
              and wave["release"] == release, "wrong delivery lineage")
        for path in paths:
            name = path["id"]
            ops = path["ops"]
            check(all(op["command"] and not op["stdin"] and op["timeout"] == 900 for op in ops),
                  "unexpected delivery tool")
            actions = [(op["kind"], op["command"]) for op in ops]
            if name in branches:
                check(2 <= len(ops) <= 23 and all(kind == "TOOL" for kind, _ in actions)
                      and actions[-1][1] == SUBMIT, "missing candidate")
            else:
                check(actions == ([("TOOL", SETUP)] if name == "setup" else jobs(name)),
                      "changed delivery or verification")
            required = ops[-1:] if name in branches else ops
            check(all((o["status"] if graph.get("digests_only") else o["feedback"]["exit_code"]) == 0
                      for o in required), "failed delivery")
