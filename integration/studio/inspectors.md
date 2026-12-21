# Studio Inspector Browser Check

Deterministic Playwright Chromium test for the RuntimeKit, virtual BLE GATT,
and Gallery import panels in AppLoop Studio (`integration/studio/inspectors.py`).

## Offline Mock Mode (Default)

Runs the real Studio server in a temporary project and `APPLOOP_HOME` with
Playwright route handlers mocking `/api/list`, `/api/runtime`, `/api/gatt`, and
`/api/gallery` for a fake running demo device. Blocks `/api/start`, `/api/stop`,
`/api/source`, and `/api/pad`.

```sh
APPLOOP_STUDIO_CHROMIUM="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
  uv run --offline --with playwright python -B integration/studio/inspectors.py
```

Checks covered:
- RuntimeKit: inspect, login (`demo-a`), account switch (`demo-b`), route change,
  profile mock (`http-500`), fetch profile, structured logs, expire, logout, reset,
  and error banner display/clearing.
- Virtual BLE GATT: reset, advertise, scan, connect, characteristic write (`FFF1`),
  read, subscribe, notify, event log, error banner, and disconnect.
- Gallery import: `@sample`, `@movie`, relative-path client validation, project
  asset import, and error banner.
- Device switching: selecting an idle device clears stale snapshots and disables
  inspector actions.
- Mobile viewport (`390×844`): opens the inspector drawer and all three panels
  without horizontal overflow.

## Live Session Mode (Optional)

Attaches Studio to a pre-existing running session without starting, stopping, or
changing any user sessions or media inputs:

```sh
python3 integration/studio/inspectors.py --live-session <32-hex-id> --project <project-dir>
```
