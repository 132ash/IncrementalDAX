#!/usr/bin/env python3
"""Small additive integration on the preserved local OverlayBD worktree."""
from pathlib import Path
import difflib
import shutil

ROOT=Path(__file__).resolve().parents[1]
TREE=ROOT/'vendor/agentenv/storage/overlaybd/src/image'
path=TREE/'image_file.rs'
s=path.read_text()
line='#[path = "materialize.rs"]\nmod materialize;\n'
if line not in s:
    s+='\n'+line
    path.write_text(s)
original=s.replace('\n'+line,'')
(ROOT/'patches/storage.patch').write_text(''.join(difflib.unified_diff(
    original.splitlines(True),path.read_text().splitlines(True),
    fromfile='a/storage/overlaybd/src/image/image_file.rs',tofile='b/storage/overlaybd/src/image/image_file.rs')))
shutil.copy2(ROOT/'src/storage/materialize.rs',TREE/'materialize.rs')
