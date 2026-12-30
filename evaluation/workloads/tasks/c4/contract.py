def _roundtrip(full):
    # Check the real corpus once at the terminal. Earlier scores are on a
    # small fixture, so no extra reader of agent-created shards is required.
    source = r"""
    source = Path('/app/c4_sample')
    expected = '24832e9d1785a59044b5395d3d8f439ef50456f1ca6fefd9e67029dacef09ed7'
""" if full else r"""
    source = Path(tmp, 'records')
    source.mkdir()
    for n in range(33):
        (source / ('chunk-%03d.json' % n)).write_bytes((b'{"text":"ok"}\n' * n))
    expected = fingerprint(source)
"""
    return r"""
def fingerprint(root):
    h = sha256()
    for item in sorted(root.iterdir()):
        if not item.is_file() or item.is_symlink():
            raise ValueError('unexpected entry')
        h.update(item.name.encode() + b'\0' + sha256(item.read_bytes()).digest())
    return h.hexdigest()

def bounded(root):
    if root.is_symlink():
        return False
    if root.is_dir():
        children = list(root.iterdir())
        return len(children) <= 30 and all(bounded(child) for child in children)
    return root.is_file() and root.stat().st_size <= 15 * 2**20

passed['compressor'] = nonempty(Path('compress.py'))
passed['decoder'] = nonempty(Path('decompress.py'))
if not passed['compressor']:
    raise ValueError('missing compressor')
with tempfile.TemporaryDirectory() as tmp:
""" + source + r"""
    out = Path(tmp, 'shards')
    result = run('python3', 'compress.py', str(source), str(out))
    passed['layout'] = result.returncode == 0 and out.is_dir() and any(out.iterdir()) and bounded(out)
    if passed['layout'] and passed['decoder']:
        result = run('python3', 'decompress.py', str(out))
        passed['restore'] = (result.returncode == 0 and not out.is_symlink()
                             and fingerprint(out) == expected)
"""


_C4_CHECKS = "compressor decoder layout restore"
C4 = dict(
    prompt="""Implement reversible sharding for the C4 corpus in /app/c4_sample and similar
flat directories of regular files. Leave the input intact. Deliver two CLIs
in /app. python3 compress.py INPUT OUTPUT creates a new directory OUTPUT with
at most 30 entries per directory and at most 15 MiB per file, including any
metadata. Use regular files and directories only. python3 decompress.py OUTPUT
must restore the original filenames and bytes in place using just the shards.
Both commands take absolute paths and must exit zero on success. The layout
limits apply to the packed form only.""",
    files=["compress.py", "decompress.py"],
    checks=_C4_CHECKS,
    body=_roundtrip(False),
    final=(_C4_CHECKS, _roundtrip(True)),
)
