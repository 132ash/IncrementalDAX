"""Import the locked single-source OverlayBD base into a sparse, private file."""
import argparse
import json
import os
from pathlib import Path
from struct import iter_unpack, unpack_from
import hashlib

from evaluation.branching.graphs import TASK_ROOT, TASKS
from evaluation.shale.src.build import KERNEL, digest
from evaluation.shale.src.index import PAGE, seal


def mappings(index, size, data_size):
    if (len(index) < PAGE or len(index) % 16 or unpack_from('<Q', index)[0] != 0x20100544D534C
            or unpack_from('<QQQ', index, 32) != (PAGE, 0, size)):
        raise ValueError('expected a hybrid LSMT base index')
    end = 0
    for lo, hi in iter_unpack('<QQ', index[PAGE:]):
        pos = (lo & ((1 << 50) - 1)) * 512
        length = (lo >> 50) * 512
        offset = (hi & ((1 << 55) - 1)) * 512
        if (hi >> 55 or any(n % PAGE for n in (pos, length, offset)) or pos < end or not length
                or offset < PAGE or offset + length > data_size or pos + length > size):
            raise ValueError('overlap, tag, zero record or invalid range in base')
        end = pos + length
        yield pos, offset, length


def prepare(cache, name, output):
    task = json.loads((TASK_ROOT / TASKS[name] / 'manifest.json').read_bytes())
    reference = task['image']['reference']
    [(entry, spec)] = [(p.parent, s) for p in (cache / 'idax-full').glob('*/prepared.json')
                       if (s := json.loads(p.read_bytes())['spec'])['images'] == [reference]]
    if spec['guest_kernel_sha256'] != digest(KERNEL):
        raise ValueError('guest kernel differs from frozen IDAX build')
    [folder] = (entry / 'native-cache').glob('base-*')
    root = json.loads((folder / 'root.json').read_bytes())
    data = folder / 'base.data'
    size = root['image_bytes']
    if (len(root['sources']) != 1 or root['generation'] != 1 or size % (2 << 20)
            or not data.samefile(root['sources'][0]['path']) or root['sources'][0]['bytes'] != data.stat().st_size):
        raise ValueError('only the locked cold base can be materialized')
    [metadata] = (entry / 'service/image-cache/configs').glob('*-image.metadata.json')
    env = json.loads(metadata.read_bytes())['base_context']['env_vars']
    index = (folder / 'base.index').read_bytes()
    spans = list(mappings(index, size, data.stat().st_size))
    # Drop privileges before creating any output. Retain just the selected
    # read-only descriptor when the prepared input cache is root-owned.
    with data.open('rb') as src:
        if os.getuid() == 0:
            os.setgroups([])
            os.setgid(int(os.environ['SUDO_GID']))
            os.setuid(int(os.environ['SUDO_UID']))
        output.mkdir(parents=True, mode=0o700)
        image = output / 'base.raw'
        hash_ = hashlib.sha256(index)
        with image.open('xb') as dst:
            dst.truncate(size)
            for pos, offset, length in spans:
                src.seek(offset)
                body = src.read(length)
                if len(body) != length:
                    raise IOError('short OverlayBD read')
                hash_.update(body)
                dst.seek(pos)
                dst.write(body)
    pages = seal(output / 'base', image)
    info = image.stat()
    details = dict(file_identity=[info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns],
                   task=task['task_id'], image=task['image'], bytes=size, pages=pages,
                   build=spec['build_id'], index_and_body_sha256=hash_.hexdigest(),
                   base_index_sha256=digest(output / 'base/index.bin'), path=env['PATH'])
    (output / 'base.json').write_text(json.dumps(details, indent=2))
    print(json.dumps(details, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cache', type=Path, required=True)
    parser.add_argument('--task', choices=TASKS, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    prepare(args.cache, args.task, args.output)
