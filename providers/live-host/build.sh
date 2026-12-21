#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 1 || "$1" != /* ]]; then
  echo "Usage: $0 <absolute_output_executable_path>" >&2
  exit 2
fi

output="$1"
source_dir="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$(dirname "$output")"

swiftc -O \
  -framework AVFoundation \
  -framework CoreImage \
  -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker "$source_dir/Info.plist" \
  -o "$output" \
  "$source_dir/Sources/main.swift" \
  "$source_dir/Sources/Stream.swift" \
  "$source_dir/Sources/Capture.swift"
