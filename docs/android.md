# Android targets on macOS

Install Android SDK Platform-Tools for ADB. To start an AppLoop emulator, also install Android Emulator and create an AVD using an SDK system image that matches the Mac’s CPU architecture. AppLoop locates tools under `ANDROID_HOME`, `ANDROID_SDK_ROOT`, the standard macOS SDK directory `~/Library/Android/sdk`, or `PATH` when no SDK root is set. ADB discovery uses the local default ADB server. [Android SDK environment variables](https://developer.android.com/tools/variables)

## Choose a target

- `apploop_android_devices` lists devices with their explicit serial, connection state, and device kind. A physical device must have USB or wireless debugging set up and authorize the host. An offline or unauthorized device is unavailable. AppLoop requires `allowDevice: true` for each operation on an existing device, including UI inspection and preview. [ADB device selection and authorization](https://developer.android.com/tools/adb)
- `apploop_android_avds` lists AVD names. Call `apploop_android_emulator_start` with `avd` and, optionally, `timeoutSeconds` (default 180, maximum 600). It returns an explicit `serial` and project-scoped `leaseId` after ADB reports boot completion. AppLoop copies the AVD profile into its private lease directory and boots headlessly with read-only mode and snapshots disabled. The original AVD disk and saved state are excluded from the lease. [Emulator command-line options](https://developer.android.com/studio/run/emulator-commandline)
- Use both `serial` and `leaseId` for owned emulator operations. When finished, call `apploop_android_emulator_stop` with the lease ID. AppLoop checks process ownership before signaling and removes the lease’s private files after exit. The project’s device list can recover a lease ID after a client disconnects.

Launchers under the same macOS user reserve a console and ADB port pair until boot succeeds or fails. The advisory locks under `~/Library/Caches/TouchRig/android-ports` span independent workspaces and Studio sessions. Empty directories are reusable. The operating system releases the lock when the launcher exits. Existing listeners, offline devices and other launchers are skipped. Always use the returned serial and lease ID.

## Verify an app

Use the same target arguments for each call.

| MCP tool | Additional arguments | Result |
| --- | --- | --- |
| `apploop_android_install` | `apk` | Installs a project-relative single APK, preserving app data when updating. |
| `apploop_android_start` | `component` | Starts an explicit activity, for example `org.example.app/.MainActivity`. |
| `apploop_android_stop` | `package` | Force-stops the named app. |
| `apploop_android_snapshot` | Optional `package` | Lists UI class names, resource IDs, enabled and clickable flags, and bounds. |
| `apploop_android_tap` | `resourceId` | Taps the center of one enabled node with usable bounds. |
| `apploop_android_wait` | `resourceId`, optional `present`, optional `timeoutSeconds` | Polls UIAutomator until the presence condition matches or the timeout expires. |
| `apploop_android_assert` | `resourceId`, optional `present` | Checks the presence condition on one UIAutomator snapshot. |
| `apploop_android_preview` | Target arguments | Returns one validated base64 PNG with pixel dimensions. |

Use fully qualified resource IDs such as `org.example.app:id/retry`. Presence defaults to true. An assertion mismatch has exit code 1. An unavailable target or unreadable UI has a separate error. Presence evidence covers the UIAutomator hierarchy of the current window or windows. Give testable controls stable resource IDs.

Snapshots omit text, content descriptions, device model metadata, and raw ADB output. Preview is an explicit screen capture that can contain whatever the device displays. AppLoop returns it in the response without storing it as an artifact. This backend exercises app installation, launch, and accessibility UI on the selected target. It provides no evidence about hardware media input or platform delivery.

## Debug RuntimeKit

Add the Android RuntimeKit bridge to the app’s Debug build, then launch the activity with `runtime: true`. This sends the activity’s `apploopRuntime` boolean Intent extra. The Android Lab example includes this bridge in its Debug variant.

Call `apploop_android_runtime` with the existing target arguments plus `package`, `operation`, and a fresh 32-character lowercase hexadecimal `requestId`. Use `inspect` to read registered Debug state, including route and login status. `perform`, `mock`, and `reset` use the RuntimeKit parameters registered by the app. Pass parameters in the optional `params` object.

For live updates, launch the new Debug SDK with `stream: true` or use `apploop_android_stream` with `operation: "connect"` on an opted-in app. Use the same target and package with `snapshot`, `changes`, `wait`, and `disconnect`. The SDK uses a lease-specific ADB reverse route and an authenticated loopback connection. See the [live state guide](runtime-stream.md).

Without a stream, the original ADB mailbox remains available. Both transports return filtered RuntimeKit data. Reusing an ID with identical arguments retrieves a confirmed receipt. When a live operation has an unknown outcome, inspect the app before attempting another action. A new ID would request a new operation.

Run the host-side tests with `python3 -m unittest discover -s tests -p 'test_android.py' -v`. These tests start local process fakes, exercise macOS lease ownership and cleanup, and simulate ADB authorization, app commands, UI, and screenshots. To verify a real AVD, list profiles, start one, install and launch a project APK, read its hierarchy and preview, assert a known resource ID, then stop the lease.

The opt-in Android Lab smoke test runs installation, activity launch, a tap and UI wait, RuntimeKit login inspection, PNG preview, and cleanup on an owned emulator. Build the Debug APK first, then run the test with an available AVD name.

```sh
APPLOOP_ANDROID_SMOKE_AVD=Pixel_Test python3 -m unittest discover -s tests -p 'test_android_smoke.py' -v
```

Set `APPLOOP_ANDROID_SMOKE_APK` to a project-relative path if the Android Lab APK is at a different location.
