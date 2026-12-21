# iOS Simulator walkthrough frame

`Preview.freeze(cancelled)` requests one JPEG and visible hierarchy from the selected foreground content window. The app chooses a window with a loaded root view and prefers the key window. It captures the image and collects the hierarchy synchronously on the same main-queue turn. The logical window dimensions and node rectangles are in points relative to the top-left of the JPEG's full viewport. The JPEG can be downscaled independently of those dimensions.

The existing authenticated preview channel uses `F` for this request. The same four-byte big-endian length is followed by UTF-8 JSON up to 3 MiB. A zero length means the frame is unavailable. `J` continues to return preview JPEG bytes on the same channel. `freeze` returns `mimeType`, bare base64 `data`, `width`, `height`, `unit`, `nodes`, `truncated`, `consistency`, and `capturedAt` in epoch milliseconds. Each node has a zero-based `index`, the earlier `parent` index or null for the root, its `class`, `bounds` as left/top/right/bottom, and `clickable`, `enabled`, and `scrollable` flags. Up to 350 nodes are returned. Reaching a hierarchy traversal limit sets `truncated`.

Filtering redacts native editable and secure inputs and embedded web views from the frozen JPEG. The provider refuses a frame when it cannot finish the privacy scan or redaction geometry is unstable. The tree skips those controls' descendants and omits their texts and identifiers. Safe-format accessibility identifiers and short visible `UILabel` and `UIButton` text can appear in the local inspection. Treat them as ephemeral. The JPEG otherwise contains the window's visible app pixels, including app content rendered by custom drawing.

## Coordinate actions

Send `tapPoint` with top-level `x` and `y`, or `swipe` with `x`, `y`, `endX`, and `endY` through the existing file bridge. All coordinates are finite numbers from 0 to 1 across the selected content window. The response uses the existing `id`, `ok`, `visible`, and `error` fields. Coordinate actions return an empty `visible` array. Inspect the next frame to observe the change.

The tap operation hit-tests through UIKit and attempts public accessibility activation or a registered control action. The swipe operation moves the hit scroll view (or an enclosing scroll view) by the drag displacement within its available content. The bridge reports failure if it cannot activate a supported control or move a scroll view. Gesture recognizers that require physical touch events and motion outside the selected content window are outside this interface.
