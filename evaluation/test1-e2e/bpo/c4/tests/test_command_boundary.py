"""Compare TOOL-level and packer exit codes with a local, disposable C4 fixture."""
from pathlib import Path

import pytest

from evaluation.workloads.runner.vm.guest_shell import PersistentBash
from evaluation.workloads.tasks.c4.frontier import ShardProbe, event_for

CALL = "python3 compress.py c4_sample shards"
LOG = CALL + " > pack.log 2>&1"
PROPAGATE = LOG + '\nrc=$?\nwc -c < pack.log\nexit "$rc"'
# Write a valid-looking file even on failure. Its layout alone cannot attest success.
PACKER = """from pathlib import Path
import sys
out = Path(sys.argv[2])
out.mkdir()
(out / 'part').write_bytes((Path(sys.argv[1]) / 'item').read_bytes())
raise SystemExit({status})
"""


def observe(root, command, status):
    (root / "c4_sample").mkdir()
    data = b"c4 test"
    (root / "c4_sample/item").write_bytes(data)
    (root / "compress.py").write_text(PACKER.format(status=status))
    shell = PersistentBash(root, {"PATH": "/usr/bin:/bin"})
    probe = ShardProbe(root)
    try:
        probe.before(command, str(root))
        response = shell.run(command, timeout=5, guard=True)
        evidence = probe.after(response)
    finally:
        shell.close()
    code = response["exit_code"]
    part = root / "shards/part"
    present = part.is_file() and part.read_bytes() == data
    return code, present, evidence["pack"], event_for(dict(status=code, c4_frontier=evidence))


CASES = [
    ("direct", CALL, 0, (0, True, "ok", "P0")),
    ("redirect", LOG, 0, (0, True, "ambiguous", None)),
    ("propagate", PROPAGATE, 0, (0, True, "ambiguous", None)),
    ("failed", CALL, 7, (7, True, "failed", None)),
    ("propagate_error", PROPAGATE, 7, (7, True, "ambiguous", None)),
    ("masked", CALL + " || true", 7, (0, True, "ambiguous", None)),
    ("removed", CALL + " && rm -r shards", 0, (0, False, "ambiguous", None)),
]


@pytest.mark.parametrize("case,command,status,expected", CASES, ids=[row[0] for row in CASES])
def test_c4_command_boundary(tmp_path, case, command, status, expected):
    assert observe(tmp_path, command, status) == expected, case
