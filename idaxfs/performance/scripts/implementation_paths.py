"""Explicit frozen implementations and per-system sharing policies."""
import argparse
from pathlib import Path
import re


def assignments(values, *, integer=False):
    result = {}
    for value in values:
        name, separator, target = value.partition('=')
        if not separator or not re.fullmatch(r'[a-z][a-z0-9-]*', name) or name in result:
            raise ValueError('expected a unique name=value: '+value)
        if integer:
            target = int(target)
            if target < 0:
                raise ValueError('negative sharing threshold')
        else:
            path = Path(target)
            if path.is_absolute() or '..' in path.parts or not target.startswith('build/'):
                raise ValueError('implementation must be a project-relative build directory')
        result[name] = target
    return result


def arguments(parser):
    parser.add_argument('--implementation', action='append', default=[], metavar='NAME=PATH')
    parser.add_argument('--system-min-native-bytes', action='append', default=[], metavar='NAME=BYTES')


def early(argv):
    parser = argparse.ArgumentParser(add_help=False)
    arguments(parser)
    args, _ = parser.parse_known_args(argv)
    return assignments(args.implementation)


def forward(args):
    return [word for option, values in (('--implementation', args.implementation),
            ('--system-min-native-bytes', args.system_min_native_bytes))
            for value in values for word in (option, value)]


def select_support(snapshot):
    import sys
    common=Path(__file__).resolve().parents[2]/'benchmarks/support'
    sys.path.insert(0,str(common))
    from implementation_imports import install
    install(Path(snapshot)/'benchmarks/support')
