# Physical iOS Device Tests (`physical_test`)

`apploop/physical_tests.py` provides the `apploop_physical_test` extension tool for running a preconfigured Xcode test plan on an explicitly selected, paired, developer-mode physical iOS device.

## Contract

- **Tool name**: `apploop_physical_test` (dispatched as `physical_test`)
- **Required arguments**:
  - `device`: CoreDevice UUID of the target physical iOS device
  - `allowDevice`: must be `true`
  - `path`: project-relative `.xcodeproj` or `.xcworkspace`
  - `scheme`: Xcode scheme name
  - `testPlan`: preconfigured Xcode test plan name
- **Optional arguments**:
  - `onlyTesting`: XCTest filter (`Target[/Class[/method]]`)
  - `timeoutSeconds`: bounded integer timeout (`1..7200`, default `600`)

## Safety & Isolation

- **Positive physical identity**: verifies via `xcrun devicectl list devices` that the target is a physical iOS/iPadOS device, paired, available, and has Developer Mode enabled. Simulators and unready devices are rejected.
- **Internal UDID mapping**: maps the CoreDevice UUID to the Xcode destination UDID (`platform=iOS,id=<UDID>`) internally only; the UDID is never returned or logged.
- **No signing or provisioning changes**: never passes `-allowProvisioningUpdates` or signing overrides, and never uninstalls or wipes user devices.
- **Project-scoped lease**: acquires an exclusive `pool.leased` lock on `physical:<device-uuid>` to prevent concurrent test runs on the same device.
- **Isolated paths & process cleanup**: runs with a fresh per-job `DerivedData` (removed after completion) and `.xcresult` under project-private `home`, in its own process group (`start_new_session=True`) with bounded `SIGTERM`/`SIGKILL` cleanup on timeout.
- **Sanitized results**: parses `xcrun xcresulttool get test-results summary --path <xcresult>` and returns only counts and a SHA-256 `resultHash`. Fails with exit code `1` on any test failure, zero tests run, or skipped-only runs; never exposes raw app logs or absolute host paths.
