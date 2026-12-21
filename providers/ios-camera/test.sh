#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
out="$(mktemp -d)"
trap 'rm -rf "$out"' EXIT
/bin/bash build.sh "$out/AppLoopCamera.dylib"
/bin/bash tests/build-audio-probe.sh "$out/AudioProbe.app"
xcrun vtool -show-build "$out/AppLoopCamera.dylib" | grep -F IOSSIMULATOR
xcrun --sdk macosx clang -fobjc-arc -Wall -Wextra -Werror -framework Foundation -framework CoreMedia \
  FrameSource.m AudioSample.m tests/FrameSourceTest.m -o "$out/frame-source-test"
mkdir "$out/Documents"
"$out/frame-source-test" "$out/Documents"
xcrun --sdk macosx clang -fobjc-arc -Wall -Wextra -Werror -framework Foundation \
  LiveSource.m tests/LiveSourceTest.m -o "$out/live-source-test"
"$out/live-source-test"
