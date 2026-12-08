#!/usr/bin/env bash
# Extract existing AgentENV tool assets; the old kernel/VMM are never executed.
set -euo pipefail
source "$(dirname "$0")/env.sh"
mkdir -p "$IDAX_SANDBOX_ROOT/build/assets" "$IDAX_SANDBOX_ROOT/runtime"
asset_image=${IDAX_ASSET_IMAGE:-ghcr.io/kvcache-ai/aenv-server@sha256:db9eb044ae3d85f9b276b9d2e5dea28cb0be95263d217ea4989f095e1d828681}
asset_container=$(docker create "$asset_image")
trap 'docker rm "$asset_container" >/dev/null' EXIT
for component in overlaybd regctl tools; do
    if [[ ! -d "$IDAX_SANDBOX_ROOT/build/assets/$component" ]]; then
        docker cp "$asset_container:/workspace/env/deps/$component" "$IDAX_SANDBOX_ROOT/build/assets/"
    fi
done
python3 - "$IDAX_SANDBOX_ROOT" <<'PY'
import json,sys
from pathlib import Path
root=Path(sys.argv[1]);tools=root/'build/assets/tools/0.1.1'
image=json.loads((tools/'image.json').read_text())
for lower in image['lowers']:lower['file']=str(tools/lower['file'])
image['download']={'enable':False}
(root/'build/tools-source.json').write_text(json.dumps(image))
(root/'build/tools-source-global.json').write_text(json.dumps({'ioEngine':2,'enableAudit':False,
    'cacheConfig':{'cacheType':'file','cacheDir':str(root/'build/tools-cache'),'cacheSizeGB':1},'download':{'enable':False}}))
PY
native="$IDAX_SANDBOX_ROOT/build/cargo/release/idax-native"
# Tools are a normal immutable LSMT image. Reuse the native reader to export it
# once, then debugfs extracts envd and the runit-enabled static busybox.
if [[ ! -s "$IDAX_SANDBOX_ROOT/build/tools-old.ext4" ]]; then
    tools_size=$("$native" size "$IDAX_SANDBOX_ROOT/build/tools-source-global.json" "$IDAX_SANDBOX_ROOT/build/tools-source.json")
    tools_layer=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["lowers"][0]["file"])' "$IDAX_SANDBOX_ROOT/build/tools-source.json")
    "$native" native-init "$IDAX_SANDBOX_ROOT/build/tools-export" "$tools_size" "$tools_layer"
    "$native" native-export "$IDAX_SANDBOX_ROOT/build/tools-export" "$IDAX_SANDBOX_ROOT/build/tools-old.ext4"
fi
