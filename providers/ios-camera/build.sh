#!/bin/bash
set -euo pipefail
if [[ $# != 1 || "$1" != /* ]]; then
  echo "Usage: $0 /absolute/path/AppLoopCamera.dylib" >&2
  exit 2
fi
out="$1"
cd "$(dirname "$0")"
mkdir -p "$(dirname "$out")"
sdk="$(xcrun --sdk iphonesimulator --show-sdk-path)"
xcrun --sdk iphonesimulator clang -target "$(uname -m)-apple-ios17.0-simulator" \
  -isysroot "$sdk" -fobjc-arc -Wall -Wextra -Werror -dynamiclib \
  -framework Foundation -framework AVFoundation -framework CoreMedia -framework CoreVideo \
  -framework CoreGraphics -framework QuartzCore \
  Camera.m FrameSource.m AudioSample.m LiveSource.m PreviewLayer.m -o "$out"
