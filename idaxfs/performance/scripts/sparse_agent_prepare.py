#!/usr/bin/env python3
"""Create measured ext4 task disks from fixed full task root trees."""
import argparse
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tarfile
import time

ROOT = Path(__file__).resolve().parents[2]


def run(*args, **kwargs):
    return subprocess.run(list(map(str, args)), check=True, **kwargs)


def unpack_layers(directory, tree):
    # GNU tar refuses symlink traversal. Whiteouts apply only within the owned
    # task tree; archive paths are validated before each layer is unpacked.
    tree.mkdir()
    for layer in sorted(directory.glob('layer-*.tar.gz')):
        with tarfile.open(layer) as archive:
            for entry in archive:
                path = Path(entry.name)
                if path.is_absolute() or '..' in path.parts:
                    raise ValueError(entry.name)
                if path.name.startswith('.wh.'):
                    parent = tree / path.parent
                    if path.name == '.wh..wh..opq':
                        if parent.is_dir() and not parent.is_symlink():
                            for child in parent.iterdir():
                                run('sudo','-n','rm','-rf','--',child)
                    else:
                        target = parent / path.name[4:]
                        if parent.resolve().is_relative_to(tree.resolve()):
                            run('sudo','-n','rm','-rf','--',target)
        run('sudo','-n','tar','--numeric-owner','--exclude=*/.wh.*','-xpf',layer,'-C',tree)


def prepare(task, inputs, output, images):
    directory = output / task
    directory.mkdir(parents=True, exist_ok=True)
    record = directory / 'fixture.json'
    if record.exists():
        raw, packed = directory/'base.ext4', directory/'packed'
        if not raw.is_file():
            raise FileNotFoundError(raw)
        if not (packed/'base.data').is_file():
            run(ROOT/'target/release/comparison-overlaybd-fixture','pack',raw,packed)
            (packed/'base.data').chmod(0o444)
        return json.loads(record.read_text())
    manifest = json.loads((inputs / (task + '.json')).read_text())
    started = time.perf_counter_ns()
    tree = directory / 'root'
    if not tree.exists():
        if task.startswith('prettier'):
            container = subprocess.check_output(['docker','create',manifest['source_image'],'/bin/true'], text=True).strip()
            try:
                inspect = json.loads(subprocess.check_output(['docker','inspect',container]))[0]
                (directory/'image-config.json').write_text(json.dumps(inspect['Config'], indent=2)+'\n')
                archive = directory / 'export.tar'
                run('docker','export','-o',archive,container)
                tree.mkdir()
                run('sudo','-n','tar','--numeric-owner','-xpf',archive,'-C',tree)
                archive.unlink()
            finally:
                run('docker','rm',container,stdout=subprocess.DEVNULL)
        else:
            unpack_layers(images/task, tree)
            config = json.loads((images/task/'image-config.json').read_text())['config']
            (directory/'image-config.json').write_text(json.dumps(config,indent=2)+'\n')
    # Reserved pseudo filesystems are mounted in the guest, while /tmp follows
    # the original image's disk-root layout. Keep source metadata and links.
    for name in ('proc','sys','dev','run'):
        (tree/name).mkdir(exist_ok=True)
    raw = directory/'base.ext4'
    allocated = int(subprocess.check_output(['sudo','-n','du','-sx','--block-size=1',tree]).split()[0])
    size = max(6 << 30, ((allocated * 3 // 2 + (1 << 30) - 1) >> 30) << 30)
    with raw.open('wb') as stream:
        stream.truncate(size)
    run('sudo','-n','mkfs.ext4','-q','-F','-b','4096','-E','lazy_itable_init=0,lazy_journal_init=0','-d',tree,raw)
    run('sudo','-n','chown',os.getuid(),raw)
    packed = directory/'packed'
    run(ROOT/'target/release/comparison-overlaybd-fixture','pack',raw,packed)
    (packed/'base.data').chmod(0o444)
    result = dict(task=task, image=manifest['source_image'], ext4_bytes=size, root_allocated_bytes=allocated,
        raw=str(raw.resolve()), packed=str(packed.resolve()), preparation_ns=time.perf_counter_ns()-started,
        env=json.loads((directory/'image-config.json').read_text()).get('Env',[]),
        tmp_mount='task ext4 /tmp; /dev/shm tmpfs; /run control tmpfs',
        identity='fixed image reference, path, size and mtime; no content digest pass')
    record.write_text(json.dumps(result,indent=2)+'\n')
    print(task, size, 'prepared',flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--inputs',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--images',type=Path,default=ROOT/'build/sparse-agent-images')
    parser.add_argument('--task',nargs='+',default=['prettier-6604','sphinx-7590','xarray-6992'])
    args=parser.parse_args()
    for task in args.task:
        prepare(task,args.inputs.resolve(),args.output.resolve(),args.images.resolve())


if __name__=='__main__':
    main()
