"""Select an explicit OverlayBD executable and record the actual host queue contract."""
import hashlib
from pathlib import Path
import subprocess


def queue_snapshot(device):
    root = Path('/sys/class/block') / Path(device).name
    queue = root/'queue'
    result = dict(device=str(device), sysfs=str(root))
    for name in ('write_cache', 'fua', 'logical_block_size', 'physical_block_size',
                 'max_sectors_kb', 'max_hw_sectors_kb'):
        path = queue/name
        result[name] = path.read_text().strip() if path.exists() else None
    stat = root/'stat'
    if stat.exists():
        result['stat'] = [int(value) for value in stat.read_text().split()]
        if len(result['stat']) >= 17:
            result['flush_completed'] = result['stat'][15]
            result['flush_milliseconds'] = result['stat'][16]
    return result


class Commands:
    def __init__(self, stock, selected):
        self.stock, self.selected = str(stock), str(selected)

    def __getattr__(self, name):
        return getattr(subprocess, name)

    def Popen(self, command, *args, **kwargs):
        command = [self.selected if str(value) == self.stock else value for value in command]
        return subprocess.Popen(command, *args, **kwargs)


def install(bench, root, selected, *, fingerprint=True):
    selected = selected.resolve()
    original = bench.OverlayBD
    bench.stock.subprocess = Commands(root/'build/agentenv-target/release/uvm-ublk-daemon', selected)
    state = {}

    class MeasuredBaseline(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            state['instance'] = self
            state['executable'] = str(selected)
            if fingerprint:
                state['executable_sha256'] = hashlib.sha256(selected.read_bytes()).hexdigest()
            state['before_vm'] = queue_snapshot(self.device)

    bench.OverlayBD = MeasuredBaseline
    return state
