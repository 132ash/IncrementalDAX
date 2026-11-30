"""Export immutable synthetic inputs and verify every copied byte."""
import json
import os
from pathlib import Path
import shutil
import subprocess


def export_fixture(raw,packed,manifest,prepared,destination,stage):
    destination.mkdir()
    subprocess.run(['cp','--sparse=always',str(raw),str(destination/'base.ext4')],check=True)
    shutil.copytree(packed,destination/'packed')
    shutil.copy2(manifest,destination/'base-manifest.json')
    shutil.copy2(prepared,destination/'base.prepared')
    pairs=[(raw,destination/'base.ext4'),(manifest,destination/'base-manifest.json'),
        (prepared,destination/'base.prepared')]+[(p,destination/'packed'/p.relative_to(packed)) for p in packed.rglob('*') if p.is_file()]
    rows=[]
    for source,target in pairs:
        with source.open('rb') as left,target.open('rb') as right:
            while True:
                a,b=left.read(1<<20),right.read(1<<20)
                assert a==b,(source,target)
                if not a:break
            os.fsync(right.fileno())
        rows.append(dict(source=str(source),copy=str(target),bytes=target.stat().st_size,byte_equal=True))
    # All owned L1s use this stable path; the source files are mounted read-only.
    base=Path('/mnt/lab/project/build/checkpoint-fixtures')/stage/'packed'
    config_path=destination/'packed/image.json';config=json.loads(config_path.read_text())
    config['lowers']=[dict(row,file=str(base/Path(row['file']).name)) for row in config['lowers']]
    if 'resultFile' in config:config['resultFile']=str(base/'result.txt')
    config_path.write_text(json.dumps(config,indent=2)+'\n')
    with config_path.open('rb') as stream:os.fsync(stream.fileno())
    for row in rows:
        if row['copy']==str(config_path):
            row['copy_byte_equal_before_relocation']=row.pop('byte_equal')
            row['source_bytes']=row.pop('bytes');row['bytes']=config_path.stat().st_size
            row['relocated']=True
    for path in destination.rglob('*'):
        if path.is_file():path.chmod(0o444)
    inventory=destination/'inventory.json'
    inventory.write_text(json.dumps(dict(files=rows,relocated_image_config=config),indent=2)+'\n')
    with inventory.open('rb') as stream:os.fsync(stream.fileno())
    for directory in [destination/'packed',destination]:
        descriptor=os.open(directory,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(descriptor)
        finally:os.close(descriptor)
