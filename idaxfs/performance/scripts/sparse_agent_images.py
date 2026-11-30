#!/usr/bin/env python3
"""Obtain fixed task root trees without calculating content digests."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
import urllib.request
import urllib.parse


def request(url, token=None):
    headers = {'Accept': 'application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json, application/vnd.oci.image.index.v1+json'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=90)


def obtain(image, directory):
    # Immutable registry IDs identify the supplied input. This downloader reads
    # their blobs directly and performs no content-digest pass over any file.
    registry, reference = image.split('/', 1)
    repository, version = reference.split('@', 1)
    scope = urllib.parse.urlencode(dict(service=registry, scope='repository:' + repository + ':pull'))
    token = json.load(request('https://' + registry + '/token?' + scope))['token']
    base = 'https://' + registry + '/v2/' + repository
    manifest = json.load(request(base + '/manifests/' + version, token))
    if 'manifests' in manifest:
        version = next(m['digest'] for m in manifest['manifests'] if m['platform']['architecture'] == 'amd64'
                       and m['platform']['os'] == 'linux')
        manifest = json.load(request(base + '/manifests/' + version, token))
    directory.mkdir(parents=True, exist_ok=True)
    (directory / 'registry-manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    config = json.load(request(base + '/blobs/' + manifest['config']['digest'], token))
    (directory / 'image-config.json').write_text(json.dumps(config, indent=2) + '\n')
    for index, layer in enumerate(manifest['layers']):
        destination = directory / f'layer-{index:03d}.tar.gz'
        if destination.exists() and destination.stat().st_size == layer['size']:
            continue
        for attempt in range(6):
            try:
                with request(base + '/blobs/' + layer['digest'], token) as src, destination.with_suffix('.pending').open('wb') as dst:
                    shutil.copyfileobj(src, dst, 8 << 20)
                if destination.with_suffix('.pending').stat().st_size != layer['size']:
                    raise IOError('layer byte length')
                destination.with_suffix('.pending').replace(destination)
                print(index, layer['size'], 'downloaded', flush=True)
                break
            except Exception as error:
                print(index, 'attempt', attempt + 1, type(error).__name__, flush=True)
                if attempt == 5:
                    raise
                time.sleep(2)
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--inputs', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--task', nargs='+', default=['sphinx-7590', 'xarray-6992'])
    args = parser.parse_args()
    for task in args.task:
        manifest = json.loads((args.inputs / (task + '.json')).read_text())
        obtain(manifest['source_image'], args.output / task)


if __name__ == '__main__':
    main()
