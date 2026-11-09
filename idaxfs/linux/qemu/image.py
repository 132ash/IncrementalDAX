"""Create a private runtime catalog referencing a prepared immutable base."""
import json
from pathlib import Path
import subprocess
import time


def file_identity(path):
    path = Path(path).resolve()
    stat = path.stat()
    return dict(path=str(path), device=stat.st_dev, inode=stat.st_ino,
                bytes=stat.st_size, mtime_ns=stat.st_mtime_ns)


def create_branch(source, destination, storage_tool, base='view1'):
    started = time.perf_counter_ns()
    result = subprocess.run([str(storage_tool), '--branch', str(source), base,
                             str(destination)], check=True, text=True, capture_output=True)
    receipt = json.loads(result.stdout)
    receipt['instance_start_ms'] = (time.perf_counter_ns() - started) / 1e6
    receipt['catalog'] = str(Path(destination).resolve())
    return receipt
