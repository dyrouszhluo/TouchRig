#!/bin/bash
set -euo pipefail
if [[ $# != 1 || "$1" != /* ]]; then
  echo "Usage: $0 /absolute/path/CaptureRecorderProbe.app" >&2
  exit 2
fi
out="$1"
cd "$(dirname "$0")"
mkdir -p "$out"
sdk="$(xcrun --sdk iphonesimulator --show-sdk-path)"
xcrun --sdk iphonesimulator swiftc -target "$(uname -m)-apple-ios17.0-simulator" \
  -sdk "$sdk" -D DEBUG -warnings-as-errors \
  ../../providers/capture-kit/Sources/CaptureRecorder.swift App.swift -o "$out/CaptureRecorderProbe"
cp Info.plist "$out/Info.plist"
