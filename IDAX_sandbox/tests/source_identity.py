#!/usr/bin/env python3
"""Check the actual restored-branch hardlink path, including EXDEV rejection."""
import errno
import json
from pathlib import Path
import sys
import tempfile

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
from broker import clone_bundle


def main():
    with tempfile.TemporaryDirectory(dir=ROOT/'runtime') as temporary:
        directory=Path(temporary);source=directory/'body'
        content=bytes(range(256))*16;source.write_bytes(content);source.chmod(0o444)
        stat=source.stat();root=directory/'root.json';metadata=directory/'idax.json'
        root.write_text(json.dumps(dict(sources=[dict(path=str(source))],nodes=[])))
        metadata.write_text(json.dumps(dict(root=str(root),bindings=[dict(path=str(source),
            device=stat.st_dev,inode=stat.st_ino,file_size=stat.st_size)])))
        alias=directory/'alias';alias.symlink_to(directory,target_is_directory=True)
        saved=clone_bundle(metadata,alias/'child');child=Path(saved['bindings'][0]['path'])
        assert child==child.resolve() and Path(saved['root'])==Path(saved['root']).resolve()
        saved=clone_bundle(alias/'child/idax.json',alias/'grandchild')
        grandchild=Path(saved['bindings'][0]['path'])
        assert grandchild==grandchild.resolve() and grandchild.stat().st_ino==stat.st_ino
        assert (child.stat().st_dev,child.stat().st_ino)==(stat.st_dev,stat.st_ino)
        source.unlink();assert child.read_bytes()==content
        with tempfile.TemporaryDirectory(dir='/dev/shm') as remote:
            target=Path(remote)/'bundle'
            assert Path(remote).stat().st_dev!=stat.st_dev,'test needs two filesystems'
            try:clone_bundle(directory/'child/idax.json',target)
            except OSError as error:assert error.errno==errno.EXDEV,error
            else:raise AssertionError('cross-filesystem source was silently copied')
            assert not list(target.iterdir()),'cross-filesystem failure published files'
    report=dict(passed=True,same_inode=True,parent_removed_child_bytes_equal=True,
        cross_filesystem='EXDEV',copied_sources=0)
    (ROOT/'results/source-identity.json').write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps(report))


if __name__=='__main__':main()
