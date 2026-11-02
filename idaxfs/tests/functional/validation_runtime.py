"""Select frozen kernel and host binaries in the existing validation transactions."""
from pathlib import Path
import subprocess
import sys

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())
sys.path.insert(0, str(ROOT / 'linux/qemu'))
from overlaybd import OverlayCheckpoint, OverlayService


class Commands:
    def __init__(self, host):
        self.host = host

    def __getattr__(self, name):
        return getattr(subprocess, name)

    def run(self, command, *args, **kwargs):
        if isinstance(command, (list, tuple)) and command:
            first = Path(command[0])
            if first.name == 'idax-control' and first.parent.name in ('debug', 'release'):
                command = [str(self.host/'idax-control'), *command[1:]]
        return subprocess.run(command, *args, **kwargs)


def configure(suite, host, kernel=None):
    host = host.resolve()
    if hasattr(suite, 'OverlayService'):
        suite.OverlayService = lambda tool, *a, **kw: OverlayService(host/'idax-overlaybd', *a, **kw)
    if hasattr(suite, 'OverlayCheckpoint'):
        suite.OverlayCheckpoint = lambda directory, qmp, catalog, tool, pid, service: OverlayCheckpoint(
            directory, qmp, catalog, host/'idax-control', pid, service)
    suite.subprocess = Commands(host)
    if kernel is not None and hasattr(suite, 'VM'):
        original_vm = suite.VM
        def vm(*args, **kwargs):
            kwargs['kernel_path'] = kernel.resolve()
            return original_vm(*args, **kwargs)
        suite.VM = vm
