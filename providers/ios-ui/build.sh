#!/bin/sh
set -eu

if [ "$#" -ne 1 ]; then
    echo "Usage: $0 <absolute_output_dylib_path>" >&2
    exit 2
fi

OUT="$1"
case "$OUT" in
    /*) ;;
    *)
        echo "Error: output path must be absolute: $OUT" >&2
        exit 2
        ;;
esac

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
SRC="$SCRIPT_DIR/AppLoopUIBridge.m"

if [ ! -f "$SRC" ]; then
    echo "Error: missing source file: $SRC" >&2
    exit 1
fi

mkdir -p "$(dirname -- "$OUT")"

SDK_PATH="$(xcrun --sdk iphonesimulator --show-sdk-path)"

xcrun --sdk iphonesimulator clang \
    -dynamiclib \
    -arch arm64 \
    -target arm64-apple-ios15.0-simulator \
    -isysroot "$SDK_PATH" \
    -fobjc-arc \
    -O2 \
    -Wall -Wextra -Werror \
    -install_name "@rpath/$(basename -- "$OUT")" \
    -framework Foundation \
    -framework Network \
    -framework UIKit \
    -framework CoreGraphics \
    -framework QuartzCore \
    -o "$OUT" \
    "$SRC" "$SCRIPT_DIR/AppLoopInspection.m"
