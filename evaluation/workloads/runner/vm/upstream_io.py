"""Select a service-private OverlayBD read mode before the daemon loads it.

AgentENV rewrites its global JSON at startup. The upstream switch changes
only root lowers. The integrated experiment changes only RAM lowers.
The installed launcher runs with the isolated Python standard library.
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
        raise ValueError('invalid daemon arguments')
    return Path(args[positions[0] + 1])


def _global_config(path, direct):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600 or
            info.st_uid != os.geteuid() or info.st_nlink != 1):
        raise ValueError('unsafe OverlayBD config')
    config = json.loads(path.read_bytes())
    if (type(direct) is not bool or not isinstance(config, dict) or
            type(config.get('ioEngine')) is not int or config['ioEngine'] != (2 if direct else 0)):
        raise ValueError('unexpected OverlayBD ioEngine')
    return path, config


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
            raise ValueError('unexpected daemon config path')
    return _global_config(root, direct)


def verify_daemon(args, output, direct):
    """Check the running daemon's config paths and return its root ioEngine."""
    try:
        _, config = _root_config(args, output, direct)
    except (OSError, RuntimeError, ValueError):
        raise ValueError('upstream daemon configuration mismatch') from None
    return config['ioEngine']


def _ram_config(output, direct):
    # The daemon gets its memory config per RPC. Bind the default location
    # to the same service and reject a separately configured memory path.
    import tomllib

    service = tomllib.loads((output / 'service.toml').read_text())
    if (Path(service['home_path']).resolve(strict=True) != output / 'service'
            or 'overlaybd_global_config_path' in service['memory_snapshot']
            or service['ublk']['overlaybd']['body_direct_io'] is not True):
        raise ValueError('unexpected RAM config location or root mode')
    path, config = _global_config(output / 'service/overlaybd/mem-overlaybd-global.json', direct)
    if config['cacheConfig']['cacheDir'] != str(output / 'service/image-cache/memory-blocks'):
        raise ValueError('unexpected RAM cache location')
    return path, config


def verify_ram_daemon(args, output, mode):
    """Read only the two validated engines into the owned daemon receipt."""
    try:
        if mode not in ('direct', 'buffered'):
            raise ValueError
        _, root = _root_config(args, output, True)
        _, config = _ram_config(output, mode == 'direct')
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        raise ValueError('integrated daemon configuration mismatch') from None
    return dict(root_io_engine=root['ioEngine'], ram_io_engine=config['ioEngine'],
                ram_lower='buffered' if config['ioEngine'] == 0 else 'direct')


def _launch(binary, output, ram):
    # Do not write to stdout. The unmodified daemon owns the ready handshake.
    try:
        if ram:
            _root_config(sys.argv, output, True)
            path, config = _ram_config(output, True)
            config['ioEngine'] = 0
        else:
            path, config = _root_config(sys.argv, output, False)
            config['ioEngine'] = 2
        with tempfile.TemporaryDirectory(dir=path.parent) as staging:
            temporary = Path(staging) / path.name
            with os.fdopen(os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'w') as stream:
                json.dump(config, stream)
            os.replace(temporary, path)
        if ram:
            verify_ram_daemon(sys.argv, output, 'buffered')
        else:
            verify_daemon(sys.argv, output, True)
        os.execv(binary, [binary, *sys.argv[1:]])
    except Exception:
        message = 'RAM I/O configuration failed' if ram else 'upstream root I/O configuration failed'
        raise SystemExit(message) from None


def install_launcher(config, output, *, ram=False):
    """Install one private launcher, leaving the other storage path unchanged."""
    binary = config['ublk']['daemon_binary_path']
    if not Path(binary).is_absolute() or not os.access(binary, os.X_OK):
        raise ValueError('invalid daemon executable')
    launcher = output / ('ram-lower-buffered' if ram else 'upstream-lower-direct')
    with os.fdopen(os.open(launcher, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o700), 'w') as stream:
        # Isolated stdlib only. exec keeps the original daemon PID and arguments.
        stream.write('#!/usr/bin/python3 -IS\n')
        stream.write(Path(__file__).read_text())
        stream.write(f'\n_launch({str(binary)!r}, Path({str(output)!r}), {ram!r})\n')
    config['ublk']['daemon_binary_path'] = str(launcher)
