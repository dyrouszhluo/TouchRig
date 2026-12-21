#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"

build="$(mktemp -d)"
trap 'rm -rf "$build"' EXIT
modcache="$build/module-cache"
mkdir -p "$modcache"

echo "[1/4] macOS standalone Swift self-test..."
xcrun --sdk macosx swiftc -swift-version 5 -DAPPLOOP_GATT_HOST_TEST -warnings-as-errors \
  -module-cache-path "$modcache" \
  AppLoopGATT.swift tests/main.swift -o "$build/gatt-tests"
"$build/gatt-tests"

echo "[2/4] iOS Simulator DEBUG compile smoke..."
sim_sdk="$(xcrun --sdk iphonesimulator --show-sdk-path)"
sim_target="arm64-apple-ios17.0-simulator"
xcrun --sdk iphonesimulator swiftc -swift-version 5 -DDEBUG -target "$sim_target" -sdk "$sim_sdk" \
  -module-name AppLoopGATT -warnings-as-errors -parse-as-library -emit-object \
  -module-cache-path "$modcache" \
  AppLoopGATT.swift -o "$build/AppLoopGATT-sim-debug.o"

echo "[3/4] iOS Simulator RELEASE stub compile smoke..."
xcrun --sdk iphonesimulator swiftc -swift-version 5 -target "$sim_target" -sdk "$sim_sdk" \
  -module-name AppLoopGATT -warnings-as-errors -parse-as-library -emit-object \
  -module-cache-path "$modcache" \
  AppLoopGATT.swift -o "$build/AppLoopGATT-sim-release.o"

echo "[4/4] Python contract tests..."
python3 -m unittest discover -s tests -p "test_*.py" -v
