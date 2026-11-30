#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/../../env.sh"
python3 linux/idax/prepare.py
mkdir -p build/qemu
cd build/qemu
if [[ ! -e build.ninja ]]; then
    ../../linux/vendor/qemu/configure --target-list=x86_64-softmmu \
        --without-default-features --enable-kvm --enable-virtfs --enable-attr \
        --disable-docs --disable-werror --extra-ldflags=-Wl,--build-id=none --with-pkgversion=memory-footprint
fi
ninja -j"${DAX_BUILD_JOBS:-8}" qemu-system-x86_64
