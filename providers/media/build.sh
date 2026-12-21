#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 1 ]]; then
  echo "Usage: $0 <absolute_output_exe_path>" >&2
  exit 2
fi

OUT="$1"
if [[ "$OUT" != /* ]]; then
  echo "Error: output path must be absolute: $OUT" >&2
  exit 2
fi

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$(dirname "$OUT")"

MODULE_CACHE="/tmp/apploop-media-module-cache"
mkdir -p "$MODULE_CACHE"

swiftc \
  -O \
  -parse-as-library \
  -module-cache-path "$MODULE_CACHE" \
  -framework Foundation \
  -framework CoreGraphics \
  -framework CoreImage \
  -framework ImageIO \
  -framework AVFoundation \
  -framework CoreMedia \
  -framework CoreVideo \
  -framework Vision \
  -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker "$SCRIPT_DIR/Info.plist" \
  -o "$OUT" \
  "$SCRIPT_DIR/Sources/main.swift"
