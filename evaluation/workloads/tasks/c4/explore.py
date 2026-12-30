"""Publish rotating C4 blocks and search for balanced validation deliveries."""

from evaluation.workloads.tasks.c4 import c4_release
from evaluation.workloads.tasks.c4.reference import _command

prepare = c4_release.publish
artifact = c4_release.artifact


def _limit(stage, i):
    # Pass a guest-side expression to the existing packing and verification
    # templates. Only the selected PATR parent carries a previous cap.
    base = c4_release.LIMITS[i]
    if not stage:
        return str(base)
    previous = f"Path('cap-{stage - 1}.txt')"
    delta = (-1, 1)[i]
    return f"(max(8, int({previous}.read_text()) + ({delta})) if {previous}.exists() else {base})"


def solve(stage, i):
    return c4_release.solve(stage, _limit(stage, i))


def score(stage, i):
    # Two readers pull shards in catalog order. Minimize the larger byte
    # count and carry the winning cap into the next release.
    return _command(f"stage, cap = {stage}, {_limit(stage, i)}\n" + """
loads = [0, 0]
for _, _, size, _ in json.loads(Path('delivery.json').read_bytes()):
    loads[loads.index(min(loads))] += size
Path(f'cap-{stage}.txt').write_text(str(cap))
print(min(loads))
""")


def verify(stage, i):
    return c4_release.verify(stage, _limit(stage, i))
