#!/usr/bin/env python3
"""One fresh runtime controller per VM group; the scheduling process stays out."""
import argparse
import json
from pathlib import Path
from session import sample


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('request', type=Path)
    request = json.loads(parser.parse_args().request.read_text())
    args = argparse.Namespace(**request['args'])
    for name in ('sources', 'binaries', 'kernel', 'baseline', 'build_source_root', 'output'):
        setattr(args, name, Path(getattr(args, name)))
    sample(Path(request['work']), Path(request['output']), Path(request['inputs']),
           request['condition'], args)


if __name__ == '__main__':
    main()
