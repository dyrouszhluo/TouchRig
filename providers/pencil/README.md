# AppLoop Pencil adapter

The adapter inserts pressure- and tilt-aware blue pen strokes into the first visible `PKCanvasView` in an active iOS Simulator scene. It works with UIKit and SwiftUI apps that host PencilKit and updates their real `PKDrawing` through public PencilKit APIs. Use it with authorized debug apps. Receipts and point notifications identify the input as synthetic with `nativePencil: false`.

## Build and launch

Build on Apple Silicon with Xcode. The build targets arm64 iOS 17 or newer in Simulator.

```sh
bash providers/pencil/build.sh /tmp/AppLoopPencil.dylib
bash providers/pencil/test.sh
```

Launch the installed debug app with the library and both opt-in variables. The adapter requires an exact bundle identifier match before accessing the app's Documents directory.

```sh
bundle=com.example.drawing
SIMCTL_CHILD_DYLD_INSERT_LIBRARIES=/tmp/AppLoopPencil.dylib \
SIMCTL_CHILD_APPLOOP_PENCIL=1 \
SIMCTL_CHILD_APPLOOP_TARGET_BUNDLE="$bundle" \
xcrun simctl launch booted "$bundle"

data="$(xcrun simctl get_app_container booted "$bundle" data)"
```

## Commands and receipts

Write a JSON object to a temporary file in the data container's `Documents` directory and atomically rename it to `apploop-pencil.in`. One producer may submit one outstanding command at a time. Read `apploop-pencil.out` until its `id` matches before sending the next command. Both filenames are relative to Documents.

```json
{
  "id": "stroke-1",
  "action": "stroke",
  "points": [
    {"x":0.2,"y":0.3,"force":0.2,"altitude":1.1,"azimuth":0.1,"time":0,"phase":"down"},
    {"x":0.5,"y":0.5,"force":0.8,"altitude":0.8,"azimuth":0.3,"time":0.1,"phase":"move"},
    {"x":0.8,"y":0.6,"force":0.4,"altitude":0.9,"azimuth":0.7,"time":0.2,"phase":"up"}
  ]
}
```

- Supply up to 2,048 points. The input limit is 2 MiB. Coordinates and force range from 0 through 1. Coordinates are fractions of the canvas viewport, with the origin at the upper left. The document conversion accounts for scroll offset and zoom. Altitude ranges from 0 through π/2 and azimuth from 0 through 2π, in radians. Time is a nonnegative, nondecreasing offset in seconds.
- A `stroke` command is `down`, zero or more `move` points, and `up` or `cancel`. An `up` commits one stroke. A `cancel` clears the preview. Commands are handled as complete batches, with timestamps carried in the stroke path.
- A hover command uses `action: "stroke"` and has one or more `hover` samples, optionally ending in `hoverEnd`. A standalone `hoverEnd` also works. Hover shows an orange cursor at the final point and clears it on `hoverEnd`, on contact, or when the canvas loses the foreground.
- `undo`, `clear`, and `status` require an empty `points` array. Undo removes the last recognizable injected stroke on the selected canvas. Clear removes all recognizable injected strokes from that canvas. Tracking is tied to the canvas instance and process. An app edit that changes the identity or geometry of an injected stroke may leave it untouched.
- Choose a fresh nonempty ID for each command and each process launch. Repeating a processed ID within a process returns its original receipt. The data container survives relaunches, so remove old command and receipt files before starting a new session.

Each atomic receipt contains `id`, `ok`, `error` (a string or null), `layer: "pencilkit-document"`, `strokeCount`, `injectedStrokeCount`, `pointCount`, `canvasFound`, `cursorVisible`, `sdkPosted`, and `nativePencil: false`. `strokeCount` counts the selected canvas's entire drawing. `injectedStrokeCount` counts recognizable strokes on that canvas. `pointCount` counts valid input samples processed, including hover and cancellation. With a canvas on the key window, `canvasRect` gives its bounds in the same app-window coordinate space as the Studio preview as normalized `x`, `y`, `width`, and `height`. Status reports `canvasFound: false` when the current screen has no canvas. Stroke, clear, and undo still return `ok: false` and a document-layer error in that case. A request without a readable ID has `id: ""` in its receipt.

## In-process point events

An app or SDK can subscribe to `NotificationCenter.default` with `Notification.Name("AppLoopPencilPoint")`. The adapter posts one notification per validated stroke, cancel, or hover point, in order and on the main thread. The notification's `object` is the selected `PKCanvasView` if available. Its `userInfo` contains:

| Key | Value |
| --- | --- |
| `id` | Command ID as a string |
| `index` | Zero-based point index within the command |
| `point` | Dictionary with `x`, `y`, `force`, `altitude`, `azimuth`, `time`, and string `phase` |
| `nativePencil` | Boolean false |

Subscribe with `object: nil` to receive valid point events even when there is no foreground canvas. The receipt's `sdkPosted` counts posts independently of the document result and indicates how many notifications were published. Receipt of those notifications is determined by the app's observer.
