#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
cargo test --features overlaybd --test a3 --test a3_overlaybd -- --nocapture
