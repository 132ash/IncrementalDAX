#!/usr/bin/env python3
"""Prepare existing frozen fixtures for the paper experiments; never edit inputs."""
import csv
import json
from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[2]
REPO = ROOT.parent
TASKS = ('xarray-6992', 'sphinx-7590', 'prettier-6604')


def run(*args, **kwargs):
    return subprocess.run(list(map(str, args)), check=True, **kwargs)


def main():
    run('docker', 'start', 'idax-m1-registry', stdout=subprocess.DEVNULL)
    workload = ROOT / 'build/workload'
    workload.mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO / 'idaxfs/benchmarks/support/agent_cache.py', workload / 'agent_cache.py')
    for task in TASKS:
        fixture = REPO / 'idaxfs/build/sparse-agent-fixtures' / task
        trace = REPO / 'moti/experiments/exp3-RL-fork/workloads' / (task + '-rl-fork')
        output = ROOT / 'build/workload/tasks' / task
        output.mkdir(parents=True, exist_ok=True)
        shutil.copytree(trace, output / 'trace', dirs_exist_ok=True)
        image = f'localhost:15000/idax/{task}:fixture'
        metadata = json.loads((fixture / 'fixture.json').read_text())
        if subprocess.run(['docker', 'image', 'inspect', image], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode:
            mount = ROOT / 'runtime' / ('paper-fixture-' + task)
            mount.mkdir(exist_ok=True)
            run('sudo', '-n', 'mount', '-o', 'loop,ro,noload', fixture / 'base.ext4', mount)
            try:
                changes = []
                for env in metadata['env']:
                    changes += ['--change', 'ENV ' + env]
                tar = subprocess.Popen(['sudo', '-n', 'tar', '-C', str(mount),
                                        '--exclude=./lost+found', '-cf', '-', '.'], stdout=subprocess.PIPE)
                try:
                    run('docker', 'import', *changes, '--change', 'WORKDIR /testbed',
                        '--change', 'CMD ["/bin/bash"]', '-', image, stdin=tar.stdout)
                finally:
                    tar.stdout.close()
                    assert tar.wait() == 0, 'fixture tar failed'
            finally:
                run('sudo', '-n', 'umount', mount)
        run('docker', 'push', image)
        st = (fixture / 'base.ext4').stat()
        counts = {}
        for path in sorted((trace / 'segments').glob('*/actions.tsv')):
            with path.open() as stream:
                counts[path.parent.name] = len(list(csv.DictReader(stream, delimiter='\t')))
        value = dict(task=task, image=image, base_commit=json.loads((trace / 'task.json').read_text())['base_commit'],
                     fixture=str((fixture / 'base.ext4').relative_to(REPO)),
                     device=st.st_dev, inode=st.st_ino, size=st.st_size, mtime_ns=st.st_mtime_ns,
                     trajectory=str(trace.relative_to(REPO)), segment_action_counts=counts,
                     environment=metadata['env'], validation='direct bytes and exit vectors; no digest gate')
        (output / 'identity.json').write_text(json.dumps(value, indent=2) + '\n')
        print(json.dumps(value), flush=True)


if __name__ == '__main__':
    main()
