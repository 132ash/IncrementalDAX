#!/usr/bin/env python3
"""Apply only the transport adapter to the isolated guest driver."""
from pathlib import Path
import difflib
import shutil

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT.parent / "idaxfs/linux/idax"
TARGET = ROOT / "vendor/linux/drivers/block/idax"
LAST = ROOT / 'build/integrated/guest-integration-last'


def main():
    patches = []
    for path in SOURCE.iterdir():
        if path.suffix not in (".c", ".h", ".inc"):
            continue
        original = path.read_text()
        changed = original.replace("&d->pci->dev", "d->dev").replace("&r->dev->pci->dev", "r->dev->dev")
        transport = changed
        if path.name == "view.h":
            changed = changed.replace("struct pci_dev *pci;", "struct pci_dev *pci;\n    struct device *dev;")
        if path.name == "idax.c":
            changed = changed.replace("d->pci = pci;", "d->pci = pci;\n    d->dev = &pci->dev;")
            changed += '\n#include "guest-platform.inc"\n'
        if path.name == 'native_cache.c':
            changed=changed.replace('#include "native_ranges.inc"', '#include "native_ranges.inc"\n#include "native_drain.inc"')
        if path.name == 'native_block.inc':
            changed=changed.replace('long idax_native_block_ioctl(', '''static int block_drain_retired(struct native_catalog *, struct idax_block_request *, u64 [8]);

long idax_native_block_ioctl(''')
            changed=changed.replace('    /* User buffers may fault on this filesystem.', '''    if (a.operation == 6) {
        ret = block_drain_retired(c, &a, values);
        if (!ret && copy_to_user(u64_to_user_ptr(a.rows), values, sizeof(values))) ret = -EFAULT;
        goto put;
    }
    /* User buffers may fault on this filesystem.''')
        destination = TARGET / path.name
        last=LAST/path.name
        if destination.exists() and destination.read_text() not in (original, changed, transport, last.read_text() if last.exists() else ''):
            raise SystemExit(f"Unrecognized local edit: {destination}")
        if changed != original:
            if not destination.exists() or destination.read_text() != changed:
                destination.write_text(changed)
            LAST.mkdir(parents=True,exist_ok=True);last.write_text(changed)
            name = "drivers/block/idax/" + path.name
            patches.extend(difflib.unified_diff(original.splitlines(True), changed.splitlines(True),
                                              fromfile="a/" + name, tofile="b/" + name))
    shutil.copy2(ROOT / "src/guest-platform.inc", TARGET / "guest-platform.inc")
    shutil.copy2(ROOT / 'src/guest/native_drain.inc', TARGET / 'native_drain.inc')
    (ROOT / "build/integrated/patches/guest-discovery.patch").write_text("".join(patches))


if __name__ == "__main__":
    main()
