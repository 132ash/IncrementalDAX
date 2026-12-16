"""Build the read-only per-page overlay once per cut, including explicit zero writes."""
import errno
import json
import os
import re

PAGE = 4096


def extents(path):
    with path.open('rb') as src:
        end = path.stat().st_size
        pos = 0
        while pos < end:
            try:
                begin = os.lseek(src.fileno(), pos, os.SEEK_DATA)
            except OSError as exc:
                if exc.errno == errno.ENXIO:
                    return
                raise
            pos = os.lseek(src.fileno(), begin, os.SEEK_HOLE)
            if begin % PAGE or pos % PAGE or pos <= begin or pos > end:
                raise ValueError('requires page-aligned data extents')
            yield begin // PAGE, pos // PAGE


def seal(directory, image, parent=None):
    """The owning VM must have stopped before calling this function."""
    image = image.resolve(strict=True)
    directory.mkdir()
    if parent:
        files = json.loads((parent / 'layers.json').read_text())
        tags = bytearray((parent / 'index.bin').read_bytes())
    else:
        files = []
        tags = bytearray(image.stat().st_size // PAGE)
    if (len(tags) * PAGE != image.stat().st_size or not tags or len(files) >= 255
            or any(image.samefile(f) for f in files)):
        raise ValueError('invalid layer')
    files.append(str(image))
    with image.open('rb') as stream:
        os.fsync(stream.fileno())
    # mmap writes can cause ext4 to allocate beyond the modified page.
    # Holes may become new zero extents. An existing nonzero source must
    # only change when the VMM reports an actual copy-up or block write.
    marks = (image.parent / 'private.bin').read_bytes() if parent else bytes(len(tags))
    if len(marks) != len(tags) or marks.count(0) + marks.count(1) != len(tags):
        raise ValueError('invalid VMM private page map')
    new = bytes([len(files)])
    remap = bytes.maketrans(b'\0', new)
    # Work in runs rather than a Python loop over 16M pages of a 64 GiB image.
    marked = 0
    for start, end in extents(image):
        tags[start:end] = tags[start:end].translate(remap)
        for run in re.finditer(b'\x01+', marks[start:end]):
            tags[start+run.start():start+run.end()] = new * (run.end() - run.start())
            marked += run.end() - run.start()
    if marked != marks.count(1):
        raise ValueError('a private page was not persisted')
    image.chmod(0o400)
    for name, data in [('layers.json', json.dumps(files).encode()), ('index.bin', tags)]:
        with (directory / name).open('xb') as f:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), 0o400)
            os.fsync(f.fileno())
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return tags.count(len(files))
