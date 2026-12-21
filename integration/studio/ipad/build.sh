#!/bin/bash
set -euo pipefail
if [[ $# != 1 || "$1" != /* ]]; then
  echo 'Usage: build.sh /absolute/path/PadProbe.app' >&2
  exit 2
fi
out="$1"
cd "$(dirname "$0")"
mkdir -p "$out"
xcrun --sdk iphonesimulator clang -target "$(uname -m)-apple-ios17.0-simulator" \
  -isysroot "$(xcrun --sdk iphonesimulator --show-sdk-path)" -fobjc-arc -Wall -Wextra -Werror \
  -framework UIKit -framework WebKit -framework CoreGraphics App.m -o "$out/PadProbe"
cp Info.plist check.js "$out/"
