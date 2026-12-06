#!/usr/bin/env python3
"""Apply only the transport adapter to the isolated guest driver."""
from pathlib import Path
import difflib
import shutil

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT.parent / "idaxfs/linux/idax"
TARGET = ROOT / "vendor/linux/drivers/block/idax"


def main():
    patches = []
    for path in SOURCE.iterdir():
        if path.suffix not in (".c", ".h", ".inc"):
            continue
        original = path.read_text()
        changed = original.replace("&d->pci->dev", "d->dev").replace("&r->dev->pci->dev", "r->dev->dev")
        if path.name == "view.h":
            changed = changed.replace("struct pci_dev *pci;", "struct pci_dev *pci;\n    struct device *dev;")
        if path.name == "idax.c":
            changed = changed.replace("d->pci = pci;", "d->pci = pci;\n    d->dev = &pci->dev;")
            changed += '\n#include "guest-platform.inc"\n'
        destination = TARGET / path.name
        if destination.exists() and destination.read_text() not in (original, changed):
            raise SystemExit(f"Unrecognized local edit: {destination}")
        if changed != original:
            destination.write_text(changed)
            name = "drivers/block/idax/" + path.name
            patches.extend(difflib.unified_diff(original.splitlines(True), changed.splitlines(True),
                                              fromfile="a/" + name, tofile="b/" + name))
    shutil.copy2(ROOT / "src/guest-platform.inc", TARGET / "guest-platform.inc")
    (ROOT / "patches/guest-discovery.patch").write_text("".join(patches))


if __name__ == "__main__":
    main()
