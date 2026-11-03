#!/usr/bin/env python3
"""Extract the pinned, locally available Prettier fixture without running it."""
import json
from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[1]
IMAGE = 'ghcr.io/timesler/swe-polybench.eval.x86_64.prettier__prettier-6604@sha256:8159d38fcbd6d5f09402d93d3e15cf2a891058ddd835a224f1d6b3357a87cc94'


def main():
    destination = ROOT / 'build/prettier-6604'
    destination.mkdir(exist_ok=False)
    # Inspect first: an absent fixture is a clear prerequisite, never a hidden
    # network download in the timed comparison.
    identity = subprocess.check_output(['docker', 'image', 'inspect', IMAGE,
        '--format', '{{.Id}}'], text=True).strip()
    container = subprocess.check_output(['docker', 'create', '--entrypoint', '/bin/true', IMAGE], text=True).strip()
    try:
        subprocess.run(['docker', 'cp', container + ':/testbed', str(destination / 'testbed')], check=True)
        (destination / 'bin').mkdir()
        subprocess.run(['docker', 'cp', container + ':/usr/local/nvm/versions/node/v16.20.2/bin/node',
                        str(destination / 'bin/node')], check=True)
    finally:
        subprocess.run(['docker', 'rm', container], check=True)
    actions = ROOT.parent / 'motivation/experiments/exp2-multi-rounds/workloads/prettier-6604/rounds'
    shutil.copytree(actions, destination / 'rounds')
    (destination / 'manifest.json').write_text(json.dumps(dict(image=IMAGE, identity=identity,
        node='16.20.2', rounds=4, actions=32), indent=2) + '\n')
    print(destination)


if __name__ == '__main__':
    main()
