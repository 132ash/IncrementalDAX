#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
mkdir -p "$IDAX_SANDBOX_ROOT/runtime/registry" "$IDAX_SANDBOX_ROOT/runtime/aenv/image-cache"
if ! docker inspect idax-m1-registry >/dev/null 2>&1; then
    docker run -d --name idax-m1-registry -p 127.0.0.1:15000:5000 \
        -v "$IDAX_SANDBOX_ROOT/runtime/registry:/var/lib/registry" registry:2
else
    docker start idax-m1-registry >/dev/null
fi
export REGCTL_CONFIG="$IDAX_SANDBOX_ROOT/runtime/regctl.json"
regctl="$IDAX_SANDBOX_ROOT/build/assets/regctl/v0.11.5/regctl"
"$regctl" registry set localhost:15000 --tls disabled
# P0-P3 use this small immutable OCI base. Normal OCI digests are retained;
# no additional whole-file digest gate is introduced by the port.
"$regctl" image copy "${IDAX_ALPINE_IMAGE:-docker.io/library/alpine:3.24.2}" localhost:15000/idax/alpine:local
