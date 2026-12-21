# Pencil transport probe

On macOS with the Xcode command line tools available:

    python3 integration/pencil-native/check.py

This compiles the original companion protocol and transport with `xcrun swiftc`.
The Swift process uses URLSession against the production Pencil Pad HTTP
handler bound to `127.0.0.1`. The default backend supplies in-process fake
receipts. The probe checks status, a three-point synthetic stroke, replay
with the same request ID, and undo. It checks the document layer and
`nativePencil: false` on every successful response.

For a user-designated, already running disposable InputLab iPad session:

    python3 integration/pencil-native/check.py --session SESSION_ID --project /path/to/project

The live mode requires a running session named InputLab with model ipad and a
visible PencilKit canvas. It sends commands to that session through the same
loopback handler. Keep the canvas foreground and avoid other drawing or undo
operations during the probe: undo removes the most recent injected stroke.
The probe checks the initial and final stroke counts. If a command fails or
times out, inspect the disposable canvas before retrying; delivery may have
occurred without confirmation. The probe never clears the canvas or stops
the session.

The temporary pairing link is passed to Swift through stdin and is never
printed. The server and compiled probe are removed at the end of the run.
