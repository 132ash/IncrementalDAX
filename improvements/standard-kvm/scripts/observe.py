"""Diagnostic only. Sample already-open RAM snapshot FDs without delaying a guest."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import time

from . import after, parity
from ..tests.ram_fds import observe


def sample(root, baseline, arm):
    mode = "A" if arm == "A" else "C"
    lock = (parity.config(root, baseline)[mode] if arm in ("A", "C") else
            after.candidate(after.stock(root, baseline), arm))
    cell = parity.prepare(root, "observe-" + arm, arm, lock)
    record = None
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(parity.stage, root, cell, "pread", "file-io", "time-pread", mode, "pread")
        while not job.done():
            try:
                item = observe(cell, mode)
                if item["status"] != "NO_SAMPLE":
                    record = item
                    break
            except (FileNotFoundError, ProcessLookupError):
                pass
            # Only the external observer yields. No changes to the exercise.
            time.sleep(.05)
        job.result()
    (cell / "lower.json").write_bytes(parity.run.canonical(record))
    print(arm, record, flush=True)
    parity.audit(cell, arm, 0, "pread", lock)
    parity.release(cell, arm)
    parity.check(record and record["status"] == "MATCH", "missing RAM lower proof")


def gate(root, baseline, name):
    """The FD sample overlaps the independent gate, never the timed cells."""
    cell = root / name
    record = None
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(after.screen, root, baseline, name, name)
        while not job.done():
            if (cell / "preparation-cleanup.json").exists():
                try:
                    item = observe(cell, "C")
                    if item["status"] != "NO_SAMPLE":
                        record = item
                        (cell / "lower.json").write_bytes(parity.run.canonical(record))
                        print(record, flush=True)
                        break
                except (FileNotFoundError, ProcessLookupError):
                    pass
            time.sleep(.05)
        job.result()
    parity.check(record and record["status"] == "MATCH" and record["ram_io_engine"] == 0, "FD check")


if __name__ == "__main__":
    for key in sys.argv[3:]:
        fn = gate if key.endswith("-buffered") else sample
        fn(Path(sys.argv[1]), Path(sys.argv[2]), key)
