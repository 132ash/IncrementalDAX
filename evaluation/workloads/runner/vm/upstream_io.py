"""Select upstream OverlayBD's local lower read mode before the daemon loads it.

AgentENV regenerates every global JSON on server startup. The unmodified
daemon caches its default ImageService before reporting ready. Only its
--global-config selects the local root lowers. Upper data uses its independent configured switch.
"""
import json
import os
from pathlib import Path
import stat
import sys
import tempfile


def _argument(args, option):
    positions = [i for i, arg in enumerate(args) if arg == option]
    if (len(positions) != 1 or positions[0] + 1 >= len(args) or
            any(arg.startswith(option + '=') for arg in args)):
        raise ValueError('invalid upstream daemon arguments')
    return Path(args[positions[0] + 1])


def _root_config(args, output, direct):
    directory = output / 'service/overlaybd'
    root = directory / 'overlaybd-global.json'
    for flag, expected in (('--global-config', root),
                           ('--resize-global-config', directory / 'resize-overlaybd-global.json'),
                           ('--config', output / 'service.toml')):
        # Resolve AgentENV's short /tmp alias but never follow a replacement
        # symlink beneath the canonical service directory.
        path = _argument(args, flag)
        if not path.is_absolute() or path.resolve(strict=True) != expected:
            raise ValueError('unexpected upstream daemon config path')
    info = root.stat()
    if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600 or
            info.st_uid != os.geteuid() or info.st_nlink != 1):
        raise ValueError('unsafe upstream root config')
    config = json.loads(root.read_bytes())
    if (type(direct) is not bool or not isinstance(config, dict) or
            type(config.get('ioEngine')) is not int or config['ioEngine'] != (2 if direct else 0)):
        raise ValueError('unexpected upstream root ioEngine')
    return root, config


def verify_daemon(args, output, direct):
    """Check the running daemon's config paths and return its root ioEngine."""
    try:
        _, config = _root_config(args, output, direct)
    except (OSError, RuntimeError, ValueError):
        raise ValueError('upstream daemon configuration mismatch') from None
    return config['ioEngine']


def _launch(binary, output):
    # Do not write to stdout. The unmodified daemon owns the ready handshake.
    try:
        root, config = _root_config(sys.argv, output, False)
        config['ioEngine'] = 2
        with tempfile.TemporaryDirectory(dir=root.parent) as staging:
            temporary = Path(staging) / root.name
            with os.fdopen(os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'w') as stream:
                json.dump(config, stream)
            os.replace(temporary, root)
        verify_daemon(sys.argv, output, True)
        os.execv(binary, [binary, *sys.argv[1:]])
    except Exception:
        raise SystemExit('upstream root I/O configuration failed') from None


def install_launcher(config, output):
    """Install a service-private launcher only for the upstream lower-direct run."""
    binary = config['ublk']['daemon_binary_path']
    if not Path(binary).is_absolute() or not os.access(binary, os.X_OK):
        raise ValueError('invalid upstream daemon executable')
    launcher = output / 'upstream-lower-direct'
    with os.fdopen(os.open(launcher, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o700), 'w') as stream:
        # Isolated stdlib only. exec keeps the original daemon PID and arguments.
        stream.write('#!/usr/bin/python3 -IS\n')
        stream.write(Path(__file__).read_text())
        stream.write(f'\n_launch({str(binary)!r}, Path({str(output)!r}))\n')
    config['ublk']['daemon_binary_path'] = str(launcher)
