"""Lossless transport of sorted page changes as contiguous logical/upper runs."""
PAGE = 4096

def encode(changes):
    runs = []
    for entry in changes:
        logical, offset = entry['logical'], entry['offset']
        assert logical % PAGE == offset % PAGE == 0
        if runs and logical == runs[-1][0] + runs[-1][2]*PAGE and offset == runs[-1][1] + runs[-1][2]*PAGE:
            runs[-1][2] += 1
        else:
            runs.append([logical, offset, 1])
    return runs

def decode(runs, count):
    assert 0 <= count <= 1048576 and sum(r[2] for r in runs) == count
    changes = []
    for logical, offset, pages in runs:
        assert logical >= 0 and offset >= 0 and logical % PAGE == offset % PAGE == 0 and pages > 0
        if changes: assert logical > changes[-1]['logical']
        changes.extend(dict(logical=logical+i*PAGE, offset=offset+i*PAGE) for i in range(pages))
    return changes
