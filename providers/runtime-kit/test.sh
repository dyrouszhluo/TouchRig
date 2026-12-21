#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
work="$(mktemp -d)"
trap 'find "$work" -depth -delete' EXIT
xcrun swiftc -swift-version 6 -D DEBUG -warnings-as-errors \
  RuntimeKit.swift RuntimeBridge.swift tests/main.swift -o "$work/test"
APPLOOP_RUNTIME=true "$work/test" "$work/bridge"
printf 'let runtime = RuntimeKit()\n' > "$work/main.swift"
if xcrun swiftc -swift-version 5 -typecheck RuntimeKit.swift RuntimeBridge.swift "$work/main.swift" \
    > "$work/release.log" 2>&1; then
  echo 'RuntimeKit is present without DEBUG' >&2
  exit 1
fi
grep -q "cannot find 'RuntimeKit' in scope" "$work/release.log"
echo 'RuntimeKit Release exclusion passed'
