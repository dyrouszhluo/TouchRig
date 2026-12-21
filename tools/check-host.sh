#!/usr/bin/env bash
# Source-only regression gate. No credentials, mobile targets or sensor inputs.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root"
if [[ "$(uname -s)" != Darwin ]]; then
    echo 'The full host gate requires a Mac with Xcode.' >&2
    exit 3
fi
scratch="$(mktemp -d "${TMPDIR:-/tmp}/apploop-host.XXXXXXXX")"
trap 'rm -rf -- "$scratch"' EXIT
unset APPLOOP_ANDROID_SMOKE_AVD APPLOOP_ANDROID_SMOKE_APK APPLOOP_P06_LIVE_SIM
unset APPLOOP_BIN APPLOOP_VARIANT APPLOOP_PROJECT
export PYTHONDONTWRITEBYTECODE=1 APPLOOP_HOME="$scratch/state"
export APPLOOP_ANDROID_TOOLCHAIN=system
echo '[host] Core, CLI, studio and adapters'
python3 -B -m unittest discover -s tests
for suite in labs/conditional/tests labs/control labs/pencil labs/photos providers/android-runtime/tests; do
    echo "[host] $suite"
    python3 -B -m unittest discover -s "$suite" -p 'test_*.py'
done
for test in ios-camera pencil runtime-kit gatt capture-kit; do
    echo "[host] $test"
    bash "providers/$test/test.sh"
done
python3 -B providers/live-host/test_live_host.py
swift test --package-path examples/pencil-companion --scratch-path "$scratch/pencil"
python3 -B integration/pencil-native/check.py
python3 -B integration/delivery/cli_smoke.py
for js in studio/*.js; do node --check "$js"; done
ruby -c tools/delivery-adapters/app_store.rb
echo '[host] Portable Skill and isolated CI run'
package="$scratch/portable skill/apploop"
python3 -B tools/package_skill.py "$package"
cmp LICENSE "$package/LICENSE"
"$package/scripts/apploop" --project "$scratch" --json describe --profile core > "$scratch/describe.json"
"$package/runtime/ci/check.sh" --project "$scratch" "$scratch/reports" offline-check
echo '[host] Passed'
