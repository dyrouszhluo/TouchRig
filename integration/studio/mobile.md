# Studio mobile acceptance check

Run this optional Playwright check from the repository root. Install Playwright and its Chromium browser as described in [the Studio integration README](README.md). You can also set `APPLOOP_STUDIO_CHROMIUM` to an existing Chromium executable.

## Supervised demo

To create and clean up both targets in one run, provision the Android Lab [Gradle cache](../../docs/gradle.md), select a test AVD and run the following command. Pass unused output filenames or omit the optional outputs. The report is the downloaded JSON, checked against the two responses before writing. Add `--webkit` for WebKit. To test the distributed version, set `APPLOOP` to the absolute path of its launcher.

```sh
python3 -B integration/studio/demo.py --avd AppLoop_API_35 --screenshot /path/to/demo.png --report /path/to/demo.json
```

The test builds the bundled apps offline, verifies a single initial Android frame and explicit refresh across a login tap, sends a synthetic PencilKit stroke, and checks that refresh stops. It then invokes both journeys through Studio, verifies 160 assertions with four resets, downloads and inspects the JSON report, and exits through the browser. The optional screenshots are the canvas and a sibling `demo-results.png`. The demo runs in an isolated temporary workspace and never starts physical capture.

## Already running lab targets

Prepare a disposable project with a fresh Studio layout and two active targets under the same project and `APPLOOP_HOME`:

- A project-owned Android emulator lease with the bundled Android Lab app in the foreground and signed out.
- A running iPad InputLab demo session with screen preview allowed, camera and microphone off, and its canvas ready. Use a synthetic session name such as the default `InputLab`. Keep other sessions out of this project for the run.

Pass the active session and lease IDs. The check discovers the Android serial by matching the lease in the project's Android device list.

```sh
python3 integration/studio/mobile.py \
  --project /path/to/disposable/project \
  --session "$SESSION_ID" \
  --lease "$LEASE_ID" \
  --screenshot /path/to/studio-mobile.png
```

The browser selects the leased emulator from the Studio device catalog, reads Android nodes, taps the Lab login button, and verifies that a second snapshot contains the signed-in indicator. It captures a single Android frame and verifies that an updating iPad preview and the Android frame both decode inside the visible canvas. The optional 1500 × 950 PNG captures the combined Studio view with any workspace name other than the stock `apploop` masked. Use synthetic demo content on both targets when taking a screenshot.

The check closes its browser and Studio server on exit. Browser layout edits are temporary. Both targets keep running, and Android Lab remains signed in after the tap. Reset Android Lab to signed out before repeating the check.
