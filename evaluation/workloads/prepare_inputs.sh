#!/bin/bash
# Online preparation only. Replays use pinned manifests from the local registry.
set -euo pipefail
cd "$(dirname "$0")/../.."
dest=${1:?directory for reference inputs}
mkdir -p "$dest"
dest=$(realpath "$dest")
for name in django; do
    read -r ref source sha < <(/usr/bin/python3 -B - "$name" <<'PY'
import json,sys
from evaluation.workloads.inputs import NAMES,PLATFORM,TASKS
name=sys.argv[1]
manifest=json.loads((TASKS/name/NAMES[name]/'manifest.json').read_bytes())
print(manifest['image']['reference'],NAMES[name].split('-')[-1],PLATFORM[name])
PY
)
    local_image=localhost:15000/opt17/$name
    if ! skopeo inspect --tls-verify=false --raw "docker://$local_image@sha256:$sha" >/dev/null 2>&1; then
        skopeo --override-os linux --override-arch amd64 copy --preserve-digests --dest-tls-verify=false \
            "docker://$ref" "docker://$local_image:base"
    fi
    skopeo inspect --tls-verify=false --raw "docker://$local_image@sha256:$sha" | sha256sum -c <(echo "$sha  -")
    if [[ ! -f "$dest/$source.diff" ]]; then
        curl -fsSL --retry 2 "https://github.com/$name/$name/pull/$source.diff" -o "$dest/$source.diff"
    fi
done
if [[ ! -f "$dest/ruff.json" ]]; then
    curl -fsSL --retry 2 https://api.github.com/repos/astral-sh/ruff/commits/4454fbf7e58c8fcd52e3dae45539f9e890a30dfb -o "$dest/ruff.json"
fi
ruff=$(/usr/bin/python3 -B -c 'from evaluation.workloads.inputs import PLATFORM; print(PLATFORM["ruff"])')
ref=localhost:15000/opt17/ruff@sha256:$ruff
if ! skopeo inspect --tls-verify=false --raw "docker://$ref" >/dev/null 2>&1; then
    bash evaluation/workloads/tasks/ruff/ruff_image.sh "$dest"
fi
skopeo inspect --tls-verify=false --raw "docker://$ref" | sha256sum -c <(echo "$ruff  -")
/usr/bin/python3 -B - "$dest" <<'PY'
from pathlib import Path
import sys
from evaluation.archive.workloads.checks import reference
for name in ('django','ruff'):
    reference(name,Path(sys.argv[1]))
PY
