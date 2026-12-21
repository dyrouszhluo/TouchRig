#!/bin/bash
set -euo pipefail
if [[ $# != 1 || "$1" != /* ]]; then
  echo "Usage: $0 /absolute/path/AppLoopPencil.dylib" >&2
  exit 2
fi
out="$1"
cd "$(dirname "$0")"
mkdir -p "$(dirname "$out")"
build="$(mktemp -d)"
trap 'rm -rf "$build"' EXIT
sdk="$(xcrun --sdk iphonesimulator --show-sdk-path)"
target="arm64-apple-ios17.0-simulator"
xcrun --sdk iphonesimulator clang -target "$target" -isysroot "$sdk" \
  -fobjc-arc -Wall -Wextra -Werror -c Bootstrap.m -o "$build/Bootstrap.o"
xcrun --sdk iphonesimulator swiftc -swift-version 5 -target "$target" -sdk "$sdk" \
  -module-name AppLoopPencil -warnings-as-errors -emit-library \
  Command.swift Pencil.swift "$build/Bootstrap.o" -o "$out"
xcrun codesign --force --sign - "$out"
