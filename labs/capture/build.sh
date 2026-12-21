#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
app="${1:?Pass the output path to CaptureProbe.app}"
mkdir -p "$app"
cp Info.plist "$app/Info.plist"
sdk=$(xcrun --sdk iphonesimulator --show-sdk-path)
xcrun --sdk iphonesimulator clang -target "$(uname -m)-apple-ios17.0-simulator" \
  -isysroot "$sdk" -fobjc-arc -Wall -Wextra -Werror -Wl,-export_dynamic \
  -framework UIKit -framework AVFoundation -framework CoreImage -framework CoreVideo \
  -framework CoreMedia -framework CoreGraphics -framework Vision Adapter.m Probe.m -o "$app/CaptureProbe"
