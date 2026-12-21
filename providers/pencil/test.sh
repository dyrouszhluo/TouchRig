#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
build="$(mktemp -d)"
trap 'rm -rf "$build"' EXIT
xcrun --sdk macosx swiftc -warnings-as-errors Command.swift tests/main.swift -o "$build/pencil-tests"
"$build/pencil-tests"
