#!/usr/bin/env python3
"""Package the supplemented raw records by experiment, with per-file hashes."""
import argparse
import gzip
import hashlib
import json
from pathlib import Path
import tarfile


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--results', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--stamp', default='20261109')
    args = parser.parse_args()
    root = args.results.resolve()
    records = json.loads((root/'supplement/commands.json').read_text())
    latest = {row['name']: row for row in records}
    assert all(row['exit_code'] == 0 for row in latest.values())
    tasks, runtimes = {}, {}
    for name, row in latest.items():
        group = ('memory' if row['suite'] == 'memory' else
                 f"preparation-{row['repeat']}" if row['suite'] == 'preparation' else 'core')
        tasks[name] = group
        for path in (root/'supplement'/name).glob('*.json'):
            result = json.loads(path.read_text())
            if result.get('result') == 'PASS' and 'systems' in result:
                run = Path(result['work']).name
                assert run not in runtimes or runtimes[run] == group
                runtimes[run] = group
    selected = ('environment', 'write', 'supplement', 'publisher-memory', 'io-accounting',
                'pilot', 'host-pressure-pilot', 'isolated-diagnostics.json', 'scope.json')
    grouped = {}
    for name in selected:
        base = root/name
        assert base.exists(), base
        for path in sorted(base.rglob('*')) if base.is_dir() else [base]:
            if not path.is_file() or path.is_symlink():
                continue
            relative = path.relative_to(root)
            group = 'core'
            if relative.parts[0] == 'supplement':
                part = relative.parts[1]
                if part == 'runtime':
                    group = runtimes[relative.parts[2]]
                else:
                    group = tasks.get(part.removesuffix('.log'), 'core')
            grouped.setdefault(group, []).append(path)
    args.output.mkdir(parents=True, exist_ok=True)
    manifest = dict(raw_record_root=str(Path('results')/root.name), archives=[], files=[])
    for group, paths in sorted(grouped.items()):
        archive = args.output/f'supplement-{args.stamp}-{group}.tar.gz'
        with archive.open('wb') as destination, gzip.GzipFile(
                filename='', fileobj=destination, mode='wb', mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode='w') as tar:
                for path in sorted(paths):
                    arcname = str(Path('results')/root.name/path.relative_to(root))
                    entry = tar.gettarinfo(str(path), arcname)
                    entry.uid = entry.gid = 0
                    entry.uname = entry.gname = ''
                    entry.mtime = 0
                    entry.mode = 0o644
                    with path.open('rb') as stream:
                        tar.addfile(entry, stream)
                    manifest['files'].append(dict(path=arcname, bytes=path.stat().st_size,
                                                  sha256=digest(path), archive=archive.name))
        metadata = dict(path=archive.name, bytes=archive.stat().st_size,
                        sha256=digest(archive), files=len(paths))
        manifest['archives'].append(metadata)
        print(json.dumps(metadata), flush=True)
    target = args.output/f'archives-{args.stamp}.manifest.json'
    target.write_text(json.dumps(manifest, indent=2, sort_keys=True)+'\n')


if __name__ == '__main__':
    main()
