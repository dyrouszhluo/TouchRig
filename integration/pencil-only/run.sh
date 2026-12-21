#!/bin/bash
set -euo pipefail

out="${1:?Specify a new evidence directory}"
if [[ "$out" != /* ]]; then out="$PWD/$out"; fi
model="${P07_DEVICE_TYPE:-iPad-Pro-11-inch-M5-16GB}"
runtime="${P07_RUNTIME:-com.apple.CoreSimulator.SimRuntime.iOS-27-3}"
if [[ ! "$model" =~ ^[A-Za-z0-9-]+$ || ! "$runtime" =~ ^com\.apple\.CoreSimulator\.SimRuntime\.iOS-[0-9-]+$ ]]; then
    echo "Expected an iOS simulator model and runtime" >&2
    exit 2
fi

cd "$(dirname "$0")"
mkdir "$out"
work="$(mktemp -d)"
device=""
cleanup() {
    status=$?
    if [[ -n "$device" ]]; then
        xcrun simctl shutdown "$device" || true
        xcrun simctl delete "$device" || status=4
    fi
    python3 -c 'import shutil, sys; shutil.rmtree(sys.argv[1])' "$work"
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

cat > "$out/stylus.json" <<'JSON'
{
  "result": "unavailable",
  "attempted": false,
  "reason": "The published virtual stylus needs Apple-private HID authorizations. This fixture uses standard simulator signing and public XCTest gestures.",
  "source": "https://github.com/auto-mobile-oss/auto-mobile/issues/13083"
}
JSON
xcodebuild -version > "$out/xcode.txt"
xcrun --sdk iphonesimulator --show-sdk-version > "$out/sdk.txt"
xcrun simctl list runtimes | grep -F -- "$runtime" > "$out/runtime.txt"
project=(-project PencilControl.xcodeproj -scheme PencilControl -derivedDataPath "$work/DerivedData")

if ! xcodebuild "${project[@]}" -destination 'generic/platform=iOS Simulator' build-for-testing > "$out/build.log" 2>&1; then
    tail -50 "$out/build.log" >&2
    exit 4
fi
device="$(xcrun simctl create "AppLoop-Pencil-Control-$$" "com.apple.CoreSimulator.SimDeviceType.$model" "$runtime")"
xcrun simctl boot "$device"
xcrun simctl bootstatus "$device" -b

if ! xcodebuild "${project[@]}" -destination "platform=iOS Simulator,id=$device" \
    -parallel-testing-enabled NO -resultBundlePath "$out/FingerControl.xcresult" \
    test-without-building > "$out/test.log" 2>&1; then
    tail -50 "$out/test.log" >&2
    exit 4
fi

container="$(xcrun simctl get_app_container "$device" org.apploop.pencil-probe data)"
cp "$container/Documents/probe.jsonl" "$out/probe.jsonl"
python3 ../../labs/pencil/verify.py "$out/probe.jsonl" \
    --require-finger --require-empty-canvas | tee "$out/summary.json"
