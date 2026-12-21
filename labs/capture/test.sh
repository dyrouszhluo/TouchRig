#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"

scratch=$(mktemp -d)
device=
cleanup() {
  if [[ -n "$device" ]]; then
    xcrun simctl shutdown "$device" >/dev/null 2>&1 || true
    xcrun simctl delete "$device"
  fi
  rm -rf "$scratch"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

./build.sh "$scratch/CaptureProbe.app"
device=$(xcrun simctl create "AppLoop P04 capture" \
  "${P04_DEVICE_TYPE:-com.apple.CoreSimulator.SimDeviceType.iPhone-18-Pro}" \
  "${P04_RUNTIME:-com.apple.CoreSimulator.SimRuntime.iOS-27-3}")
xcrun simctl boot "$device"
xcrun simctl bootstatus "$device" -b >/dev/null
xcrun simctl install "$device" "$scratch/CaptureProbe.app"
SIMCTL_CHILD_AL_EXTERNAL=0 xcrun simctl launch "$device" dev.apploop.captureprobe --self-test >/dev/null
container=$(xcrun simctl get_app_container "$device" dev.apploop.captureprobe data)
result="$container/Documents/result.txt"
for ((attempt = 0; attempt < 120; attempt++)); do
  if [[ -f "$result" ]]; then
    cat "$result"
    rg -q '^PASS ' "$result"
    exit
  fi
  sleep 1
done
echo "Timed out waiting for the capture result" >&2
exit 1
