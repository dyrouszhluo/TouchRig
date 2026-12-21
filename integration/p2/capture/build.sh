#!/bin/bash
set -euo pipefail
if [[ $# != 1 || "$1" != /* ]]; then
  echo "Usage: $0 /absolute/path/CaptureProbe.app" >&2
  exit 2
fi
out="$1"
cd "$(dirname "$0")"
mkdir -p "$out"
sdk="$(xcrun --sdk iphonesimulator --show-sdk-path)"
xcrun --sdk iphonesimulator clang -target "$(uname -m)-apple-ios17.0-simulator" \
  -isysroot "$sdk" -fobjc-arc -Wall -Wextra -Werror \
  -framework UIKit -framework AVFoundation -framework CoreMedia -framework CoreVideo \
  -framework QuartzCore -framework CoreGraphics App.m -o "$out/CaptureProbe"
cp Info.plist "$out/Info.plist"
