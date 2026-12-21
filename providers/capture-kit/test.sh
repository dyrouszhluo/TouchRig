#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
camera="$PWD/../ios-camera"
xcrun --sdk macosx clang -fobjc-arc -Wall -Wextra -Werror -c "$camera/AudioSample.m" -o "$work/AudioSample.o"
xcrun --sdk macosx swiftc -D DEBUG -D APPLOOP_CAPTUREKIT_HOST_TEST -warnings-as-errors \
  -import-objc-header "$camera/AudioSample.h" Sources/CaptureRecorder.swift Tests/main.swift \
  "$work/AudioSample.o" -o "$work/recorder-test"
"$work/recorder-test"
bash ../../integration/capture-kit/build.sh "$work/CaptureRecorderProbe.app"

# Release and ordinary macOS Debug builds must have no CaptureRecorder symbol.
simulator_sdk="$(xcrun --sdk iphonesimulator --show-sdk-path)"
xcrun --sdk iphonesimulator swiftc -target "$(uname -m)-apple-ios17.0-simulator" \
  -sdk "$simulator_sdk" -emit-object Sources/CaptureRecorder.swift -o "$work/sim-release.o"
xcrun --sdk macosx swiftc -D DEBUG -emit-object Sources/CaptureRecorder.swift -o "$work/mac-debug.o"
symbols="$(xcrun nm "$work/sim-release.o" "$work/mac-debug.o")"
if [[ "$symbols" == *CaptureRecorder* ]]; then
  echo "CaptureRecorder was compiled outside an opted-in Debug target" >&2
  exit 1
fi
