#!/bin/bash
set -euo pipefail
out="${1:?Specify a new evidence directory}"
if [[ "$out" != /* ]]; then out="$PWD/$out"; fi
cd "$(dirname "$0")"
runtime="${2:-com.apple.CoreSimulator.SimRuntime.iOS-27-3}"
mkdir "$out"
work="$(mktemp -d)"
device=""
cleanup() {
    if [[ -n "$device" ]]; then
        xcrun simctl shutdown "$device" || true
        xcrun simctl delete "$device"
    fi
    rm -rf "$work"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
app="$work/PencilProbe.app"
mkdir "$app"
cp Info.plist "$app/Info.plist"
sdk="$(xcrun --sdk iphonesimulator --show-sdk-path)"
xcrun --sdk iphonesimulator swiftc -sdk "$sdk" -target "$(uname -m)-apple-ios17.0-simulator" \
    ../../providers/pencil/Replay.swift Probe.swift App.swift -o "$app/PencilProbe"
codesign --force --sign - "$app"
xcodebuild -version > "$out/xcode.txt"
xcrun --sdk iphonesimulator --show-sdk-version > "$out/sdk.txt"
xcrun simctl list runtimes | grep -F -- "$runtime" > "$out/runtime.txt"
xcrun simctl io help > "$out/simctl-io.txt" 2>&1 || true
entries=(iPhone-18-Pro iPad-Pro-11-inch-M5-16GB)
if [[ -n "${P07_DEVICE_TYPE:-}" ]]; then entries=("$P07_DEVICE_TYPE"); fi
for entry in "${entries[@]}"; do
    if [[ ! "$entry" =~ ^[A-Za-z0-9-]+$ ]]; then
        echo "Invalid simulator device type" >&2
        exit 2
    fi
    device="$(xcrun simctl create "P07-$entry-$$" "com.apple.CoreSimulator.SimDeviceType.$entry" "$runtime")"
    xcrun simctl boot "$device"
    xcrun simctl bootstatus "$device" -b
    xcrun simctl install "$device" "$app"
    xcrun simctl launch "$device" org.apploop.pencil-probe
    if [[ "${P07_INTERACTIVE:-0}" == 1 ]]; then
        developer="$(xcode-select -p)"
        hub="$developer/../Applications/DeviceHub.app"
        if [[ -d "$hub" ]]; then
            open -a "$hub"
        else
            open -a "$developer/Applications/Simulator.app" --args -CurrentDeviceUDID "$device"
        fi
        read -r -p "In P07-$entry-$$, drag across the UIKit panel and Pencil-only canvas, then press Return. "
    fi
    container="$(xcrun simctl get_app_container "$device" org.apploop.pencil-probe data)"
    evidence="$container/Documents/probe.jsonl"
    for ((attempt=0; attempt<30; attempt++)); do
        if [[ -f "$evidence" ]] && grep -q '"system.baseline.canvasStrokeCount"' "$evidence"; then break; fi
        sleep 1
    done
    cp "$evidence" "$out/$entry.jsonl"
    verify=(python3 verify.py "$out/$entry.jsonl")
    if [[ "${P07_REQUIRE_SYSTEM:-0}" == 1 ]]; then verify+=(--require-system); fi
    if [[ "${P07_INTERACTIVE:-0}" == 1 ]]; then verify+=(--require-finger); fi
    "${verify[@]}" | tee "$out/$entry-summary.json"
    xcrun simctl shutdown "$device"
    xcrun simctl delete "$device"
    device=""
done
