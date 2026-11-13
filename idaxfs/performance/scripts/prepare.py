#!/usr/bin/env python3
"""Prepare identical complete source trees and byte oracles for both systems."""
import argparse
import ctypes as C
import json
import os
import mmap
from pathlib import Path
import shutil
import subprocess
import tarfile
import time

from workloads import ROOT, FROZEN, CASES, workload, create_input_script
from runtime import save


def cached_bytes(path):
    size = path.stat().st_size
    if not size:
        return 0
    with path.open('rb') as stream, mmap.mmap(stream.fileno(), size, access=mmap.ACCESS_COPY) as mapping:
        buffer = (C.c_char * size).from_buffer(mapping)
        try:
            flags = (C.c_ubyte * ((size + 4095) // 4096))()
            if C.CDLL(None).mincore(C.c_void_p(C.addressof(buffer)), C.c_size_t(size), flags):
                raise OSError('mincore failed')
            return sum(bool(flag & 1) for flag in flags) * 4096
        finally:
            del buffer


def evict_base_cache(directory):
    """Drop only fixture backing caches, outside measurement, and verify residency."""
    seen, rows = set(), []
    for root in (directory / 'normalized', directory / 'packed'):
        for path in sorted(root.rglob('*')):
            if not path.is_file():
                continue
            st = path.stat()
            identity = (st.st_dev, st.st_ino)
            if identity in seen:
                continue
            seen.add(identity)
            before = cached_bytes(path)
            with path.open('rb') as stream:
                os.fsync(stream.fileno())
                os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            after = cached_bytes(path)
            rows.append(dict(path=str(path.relative_to(directory)), bytes=st.st_size,
                             before_resident_bytes=before, after_resident_bytes=after))
            if after:
                raise RuntimeError(f'fixture cache eviction incomplete: {path}: {after}')
    return rows


def environment(checkout, worker, tools):
    return dict(os.environ, LC_ALL='C', TZ='UTC', PYTHONDONTWRITEBYTECODE='1',
        PATH=str(tools) + ':' + os.environ['PATH'], AGENT_WORKER=str(worker),
        GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_COUNT='2',
        GIT_CONFIG_KEY_0='safe.directory', GIT_CONFIG_VALUE_0=str(checkout),
        GIT_CONFIG_KEY_1='core.quotePath', GIT_CONFIG_VALUE_1='false')


def command_outputs(steps, checkout, tools, worker):
    outputs = []
    for action in steps:
        result = subprocess.run(['bash', '-e', '-o', 'pipefail', '-c',
            action['command'].replace('@TOOLS@', str(tools))], cwd=checkout,
            env=environment(checkout, worker, tools), capture_output=True, check=True, timeout=180)
        outputs.append(dict(name=action['name'], stdout=result.stdout.decode(), stderr=result.stderr.decode()))
    return outputs


def prepare(app, source, directory, binaries, filesystem_bytes=1 << 30, *, normalize=True, workers=4):
    started = time.perf_counter_ns()
    spec = workload(app)
    directory.mkdir(parents=True, exist_ok=False)
    tree, tools = directory / 'tree', directory / 'tools'
    checkout = tree / 'repo'
    checkout.mkdir(parents=True)
    tools.mkdir()
    # git archive exports the requested revision without changing the supplied checkout.
    archive = directory / 'source.tar'
    with archive.open('wb') as stream:
        subprocess.run(['git', '-C', str(source), 'archive', spec['base_commit']], stdout=stream, check=True)
    with tarfile.open(archive) as tar:
        tar.extractall(checkout, filter='data')
    archive.unlink()
    target = checkout / spec['source']
    if target.read_bytes() != (FROZEN / app / 'original-source').read_bytes():
        raise ValueError('source revision does not match the frozen agent edit')
    for relative in CASES[app]['directories']:
        if not (checkout / relative).is_dir():
            raise ValueError(f'missing repository directory: {relative}')
    env = environment(checkout, 0, tools)
    subprocess.run(['git', 'init', '-q'], cwd=checkout, env=env, check=True)
    subprocess.run(['git', 'add', '-f', '.'], cwd=checkout, env=env, check=True)
    # A real HEAD makes git status meaningful, and keeps the image self-contained.
    subprocess.run(['git', '-c', 'user.name=Agent benchmark', '-c', 'user.email=agent@example.invalid',
        'commit', '-qm', 'Task source revision ' + spec['base_commit']], cwd=checkout,
        env=dict(env, GIT_AUTHOR_DATE='2000-01-01T00:00:00Z', GIT_COMMITTER_DATE='2000-01-01T00:00:00Z'), check=True)
    shutil.copy2(FROZEN / app / 'edit.py', tools / 'edit.py')
    (tools / 'create_input.py').write_text(create_input_script(app))
    shutil.copy2(shutil.which('rg'), tools / 'rg')
    entries = [p for p in checkout.rglob('*') if p.is_file() and '.git' not in p.relative_to(checkout).parts]
    spec.update(repository_files=len(entries), repository_bytes=sum(p.stat().st_size for p in entries),
                filesystem_bytes=filesystem_bytes, workers=workers)
    save(directory / 'workload.json', spec)
    raw = directory / 'base.ext4'
    with raw.open('xb') as stream:
        stream.truncate(spec['filesystem_bytes'])
    subprocess.run(['mkfs.ext4', '-q', '-F', '-b', '4096', '-N', '65536', '-J', 'size=32',
                    '-d', str(tree), str(raw)], check=True)
    if normalize:
        subprocess.run([str(binaries / 'idax-filesystem-fixture'), str(raw), str(directory / 'normalized')], check=True)
    subprocess.run([str(binaries / 'comparison-overlaybd-fixture'), 'pack', str(raw), str(directory / 'packed')], check=True)
    expected = directory / 'expected'
    expected.mkdir()
    # Run reference commands only during fixture preparation, outside all measurements.
    for worker in range(workers):
        subprocess.run(['git', 'reset', '--hard', '-q', 'HEAD'], cwd=checkout, env=env, check=True)
        (checkout / spec['example']).unlink(missing_ok=True)
        row = dict(browse=command_outputs(spec['browse'], checkout, tools, worker), turns=[])
        for number, turn in enumerate(spec['turns'], 1):
            output = command_outputs(turn['steps'], checkout, tools, worker)
            states = {}
            for relative in turn['verify']:
                filename = f'{worker}-{number}-{len(states)}.content'
                shutil.copyfile(checkout / relative, expected / filename)
                states[relative] = filename
            row['turns'].append(dict(outputs=output, contents=states))
        save(expected / f'{worker}.json', row)
    shutil.rmtree(tree)
    save(directory / 'preparation.json', dict(elapsed_ms=(time.perf_counter_ns() - started) / 1e6,
        repository_files=spec['repository_files'], repository_bytes=spec['repository_bytes'],
        source=str(source), base_commit=spec['base_commit'],
        filesystem_header=subprocess.check_output(['dumpe2fs', '-h', str(raw)], text=True, stderr=subprocess.DEVNULL)))
    return spec


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--app', choices=CASES, required=True)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--binaries', type=Path, default=ROOT / 'target/release')
    args = parser.parse_args()
    print(json.dumps(prepare(args.app, args.source.resolve(), args.output.resolve(), args.binaries.resolve()), indent=2))


if __name__ == '__main__':
    main()
