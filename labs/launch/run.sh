#!/bin/bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
OUT="${P01_OUT:-$ROOT/build}"
UDID="${1:-}"
if [[ -z "$UDID" ]]; then
  UDID="$(xcrun simctl create P01-Disposable 'iPhone 17' 'iOS 27.3')"
  OWN_DEVICE=1
else OWN_DEVICE=0; fi
cleanup() { if [[ "$OWN_DEVICE" == 1 ]]; then xcrun simctl shutdown "$UDID" >/dev/null 2>&1 || true; xcrun simctl delete "$UDID" >/dev/null 2>&1 || true; fi; }
trap cleanup EXIT
mkdir -p "$OUT/P01Probe.app" "$OUT/logs"
SDK=$(xcrun --sdk iphonesimulator --show-sdk-path)
clang -fobjc-arc -isysroot "$SDK" -mios-simulator-version-min=15.0 "$ROOT/Probe.m" -framework UIKit -o "$OUT/P01Probe.app/Probe"
clang -fobjc-arc -isysroot "$SDK" -mios-simulator-version-min=15.0 -dynamiclib "$ROOT/Handshake.m" -framework Foundation -o "$OUT/Handshake.dylib"
cp "$ROOT/Info.plist" "$OUT/P01Probe.app/Info.plist"
xcrun simctl boot "$UDID" 2>/dev/null || true
xcrun simctl bootstatus "$UDID" -b >/dev/null
xcrun simctl install "$UDID" "$OUT/P01Probe.app"
TARGET=local.apploop.p01.probe
mkdir -p "$OUT/Control.app"
cp "$OUT/P01Probe.app/"* "$OUT/Control.app/"
plutil -replace CFBundleIdentifier -string "$TARGET.control" "$OUT/Control.app/Info.plist"
xcrun simctl install "$UDID" "$OUT/Control.app"
for MODE in normal enhanced control normal_again; do
  bundle=$TARGET
  [[ $MODE != control ]] || bundle=$TARGET.control
  MARK="$(xcrun simctl get_app_container "$UDID" "$bundle" data)/Documents/$MODE.handshake"
  rm -f "$MARK"
  unset SIMCTL_CHILD_DYLD_INSERT_LIBRARIES
  export SIMCTL_CHILD_P01_HANDSHAKE_FILE="$MARK"
  if [[ $MODE == enhanced ]]; then
    export SIMCTL_CHILD_DYLD_INSERT_LIBRARIES="$OUT/Handshake.dylib"
  fi
  result=$(xcrun simctl launch --terminate-running-process "$UDID" "$bundle")
  echo "$MODE $result"
  sleep 1
  if [[ $MODE == enhanced ]]; then
    grep -F "pid=${result##*: } version=1" "$MARK"
  else
    [[ ! -e "$MARK" ]]
  fi
done
echo "PASS P01"
