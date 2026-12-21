# Gallery Provider

Offline helper for iOS Simulator Photo Library media import (`xcrun simctl addmedia`).

## Files

- `make_movie.swift`: Standalone macOS Swift/AVFoundation tool that generates a deterministic 1-second 160x120 H.264 `.mp4`/`.mov` fixture for `@movie` without FFmpeg, network access, or credentials.

## Notes

- `@sample` is generated directly in Python (`apploop/gallery.py`) using only the standard library.
- Project assets must reside under `<project>/apploop/media/` as regular, non-symlinked, non-hardlinked files under 30 MiB (`png`, `jpeg`, `mp4`, `mov`).
- `xcrun simctl addmedia` imports into the simulator's Photo Library only (`layer: "simctl-addmedia"`, `uiSelected: false`); it does not claim in-app picker selection.

The 1.7 KB test pattern in `sample.mp4` was generated locally by `make_movie.swift`. AppLoop verifies its digest and sends it without compiling on every import. Source-only copies can generate it on demand. An import receipt does not assert the user selected the item.
