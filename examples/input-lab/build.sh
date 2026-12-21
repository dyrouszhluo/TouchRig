#!/bin/bash
set -euo pipefail
if [[ $# != 1 || "$1" != /*.app ]]; then
  echo "Usage: $0 /absolute/path/InputLab.app" >&2
  exit 2
fi

out="$1"
cd "$(dirname "$0")"
mkdir -p "$out"
sdk="$(xcrun --sdk iphonesimulator --show-sdk-path)"
sources=(main.swift MediaCapture.swift)
flags=()
case "${CONFIGURATION:-Debug}" in
  Debug)
    flags+=(-D DEBUG -g -Onone)
    sources+=(RuntimeDemo.swift ../../providers/runtime-kit/RuntimeKit.swift ../../providers/runtime-kit/RuntimeBridge.swift)
    if [[ -f ../../providers/gatt/AppLoopGATT.swift ]]; then
      flags+=(-D APPLOOP_GATT)
      sources+=(../../providers/gatt/AppLoopGATT.swift)
    fi
    ;;
  Release) flags+=(-O) ;;
  *) echo 'CONFIGURATION must be Debug or Release' >&2; exit 2 ;;
esac
xcrun --sdk iphonesimulator swiftc -swift-version 5 -warnings-as-errors \
  -target arm64-apple-ios17.0-simulator -sdk "$sdk" \
  ${flags[@]+"${flags[@]}"} "${sources[@]}" -o "$out/InputLab"
cp Info.plist "$out/Info.plist"
codesign --force --sign - "$out"
