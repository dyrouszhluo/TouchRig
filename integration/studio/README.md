# Studio browser check

Run from the repository root with Python and the optional Playwright test dependency.

```sh
python3 -m pip install playwright
python3 -m playwright install chromium
python3 integration/studio/check.py
```

The default check runs headless on loopback. It exercises drag, zoom, add, edit,
delete, layout restoration in a fresh browser context and Studio server, and a
390 × 844 viewport. It also opens `canvas --pencil`, draws and adjusts pressure
on the scratch sheet, tests undo, cancellation, blur and reset, and verifies
that local practice starts no simulator. Set `APPLOOP_STUDIO_CHROMIUM` to use an existing Chromium
executable.

For a second engine, install WebKit with `python3 -m playwright install webkit`
and run `python3 integration/studio/check.py --webkit`. This exercises the same
layout through the production server, including same-origin POST requests.
The optional Chromium pen simulation uses CDP and runs separately.

On a Mac with Xcode and an installed iPad simulator runtime, add `--simulator` to
start one dedicated iPad InputLab through Studio. It checks the live preview,
mouse hover, pressure changes during a drag, angles, cancellation, quick dots,
undo, clearing, InputLab readback, and loopback QR pairing with simulated pen pressure
and tilt. It verifies revocation and waits for the simulator lease to clean up,
including after a failed check. Camera and microphone stay off. Both modes use
temporary AppLoop state and project directories and write no test captures.

## iPad WebKit

Run `python3 integration/studio/ipad/check.py` with Xcode and an iPad Simulator runtime.
No Playwright installation is needed. One disposable iPad runs Input Lab. A second
loads Pencil Pad in an ephemeral WKWebView over loopback. It sends a synthetic
finger sequence and a pen stroke through the unmodified web page, then compares
the delivery message with the receiving application's stroke and SDK counters.
The test checks that pressure and angle vary. It cannot verify physical pencil
input, UIKit events, or connectivity between separate physical devices.

## Android watch

Run `python3 integration/studio/watch.py` for the offline fixture check of
explicit watch, refresh cadence, stopping, reload, errors, and lease changes.
It uses the local Studio with mocked device responses and never connects to a
device. Use `--webkit` for WebKit or `APPLOOP_STUDIO_CHROMIUM` for an existing
Chromium executable.
