#!/usr/bin/env python3
"""Package a prepared layout for the isolated host with one body copy."""
import argparse,json,os,shutil,subprocess
from pathlib import Path


def run(*args):subprocess.run(list(map(str,args)),check=True)


def main():
    p=argparse.ArgumentParser();p.add_argument('layout',type=Path);p.add_argument('--training',type=Path,required=True)
    p.add_argument('--catalog',type=Path);p.add_argument('--manifest',type=Path);p.add_argument('--output',type=Path)
    a=p.parse_args();root=Path(__file__).resolve().parents[2];layout=a.layout.resolve()
    if not (layout/'packed').exists():run(root/'target/release/comparison-overlaybd-fixture','pack',layout/'base.ext4',layout/'packed')
    (layout/'packed/base.data').chmod(0o444)
    disk=a.output.resolve() if a.output else layout/'fixture.ext4'
    if disk.exists():raise FileExistsError(disk)
    with disk.open('wb') as f:f.truncate(12<<30)
    run('mkfs.ext4','-q','-F','-E','lazy_itable_init=0,lazy_journal_init=0',disk)
    mount=layout/'fixture-mount';mount.mkdir()
    run('mount','-o','loop',disk,mount)
    try:
        target=mount/'project/build/sparse-agent-fixtures/xarray-6992';target.mkdir(parents=True)
        (target/'base.ext4').symlink_to('/host/'+str((layout/'base.ext4').relative_to(root)))
        run('cp','-a',layout/'packed',target/'packed')
        config=json.loads((target/'packed/image.json').read_text())
        config.update(lowers=[dict(file='/mnt/lab/project/build/sparse-agent-fixtures/xarray-6992/packed/base.data')],resultFile='/mnt/lab/project/runtime/packed-result.txt')
        (target/'packed/image.json').write_text(json.dumps(config))
        shutil.copy2(root/'build/sparse-agent-fixtures/xarray-6992/fixture.json',target/'fixture.json')
        trained=json.loads(a.training.read_text())['common_cache']['instances'][0]['files']
        (target/'heat.json').write_text(json.dumps({r['file']:r['ranges'] for r in trained}))
        if a.catalog:shutil.copy2(a.catalog,target/'base.prepared')
        if a.manifest:shutil.copy2(a.manifest,target/'base-manifest.json')
        os.sync()
    finally:run('umount',mount)
    mount.rmdir()
    if 'SUDO_UID' in os.environ:os.chown(disk,int(os.environ['SUDO_UID']),int(os.environ['SUDO_GID']))
    print(disk,flush=True)

if __name__=='__main__':main()
