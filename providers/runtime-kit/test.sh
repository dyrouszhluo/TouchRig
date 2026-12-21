#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
work="$(mktemp -d)"
trap 'find "$work" -depth -delete' EXIT
xcrun swiftc -swift-version 6 -D DEBUG -warnings-as-errors \
  RuntimeKit.swift RuntimeBridge.swift tests/main.swift -o "$work/test"
APPLOOP_RUNTIME=true "$work/test" "$work/bridge"
bundle="$work/StreamTest.app/Contents"
mkdir -p "$bundle/MacOS"
cat > "$bundle/Info.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>dev.apploop.runtime-stream-test</string>
<key>CFBundleExecutable</key><string>StreamTest</string>
</dict></plist>
EOF
xcrun swiftc -swift-version 6 -D DEBUG -warnings-as-errors \
  RuntimeKit.swift RuntimeBridge.swift tests/stream/main.swift -o "$bundle/MacOS/StreamTest"
python3 tests/stream/test.py "$bundle/MacOS/StreamTest"
printf 'let runtime = RuntimeKit()\n' > "$work/main.swift"
if xcrun swiftc -swift-version 5 -typecheck RuntimeKit.swift RuntimeBridge.swift "$work/main.swift" \
    > "$work/release.log" 2>&1; then
  echo 'RuntimeKit is present without DEBUG' >&2
  exit 1
fi
grep -q "cannot find 'RuntimeKit' in scope" "$work/release.log"
echo 'RuntimeKit Release exclusion passed'
