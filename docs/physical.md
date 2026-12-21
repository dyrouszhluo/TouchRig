# Physical iOS Backend (`apploop/physical.py`)

AppLoop's physical iOS backend wraps `xcrun devicectl` using structured JSON output (`--json-output`) and explicit argument lists (no shell invocation).

## Tools

| Tool | Required Args | Description |
|---|---|---|
| `apploop_physical_devices` | *(none)* | Read-only CoreDevice discovery. Filters out simulators and non-iOS devices. |
| `apploop_physical_install` | `device`, `app`, `allowDevice` | Validates and installs a signed iPhoneOS `.app` bundle from inside the trusted project. |
| `apploop_physical_start` | `device`, `bundleId`, `allowDevice` | Launches an installed app on the target physical device and records project-scoped PID ownership. |
| `apploop_physical_stop` | `device`, `pid`, `allowDevice` | Terminates a process only if it was started by AppLoop for this project and still matches live process identity. |
| `apploop_physical_status` | `device`, `bundleId`, `allowDevice` | Reports whether `bundleId` is installed and lists currently running AppLoop-owned PIDs. |

## Security and Privacy Guarantees

- **Explicit opt-in**: `physical_install`, `physical_start`, `physical_stop`, and `physical_status` require `allowDevice: true`.
- **Redacted discovery**: `physical_devices` returns only the CoreDevice UUID (`device`), `platform`, `productType`, `osVersion`, `paired`, `developerMode`, and `state`. Raw serial numbers, UDIDs, ECIDs, user-assigned device names, hostnames, and host paths are omitted.
- **Trusted, signed iPhoneOS bundles only**: `physical_install` rejects absolute paths, `..` traversal, symlinks escaping the project root, non-`iphoneos` `Info.plist` metadata, non-iOS Mach-O binaries (`xcrun vtool -show-build`), and unsigned or ad-hoc signed bundles (`codesign --verify --deep --strict` and `codesign -dv`).
- **Fail-closed PID ownership**: `physical_start` stores a project-scoped ownership record (including a SHA-256 hash and basename of the launched executable) in private state under `home`. `physical_stop` verifies both the ownership record and live process identity via `devicectl device info processes` before calling `devicectl device process terminate`. Unowned PIDs and reused PIDs fail closed.
- **No destructive or injection operations**: Uninstall, device erase, dylib/environment injection, and arbitrary launch arguments are not supported.
- **No absolute paths in errors**: All `Fault` messages are sanitized.

## XCUITest Physical Acceptance Path

When running XCUITest acceptance against an approved physical iOS device:

1. **Discover the target device** (read-only):
   - Call `apploop_physical_devices` and confirm `paired: true`, `developerMode: "enabled"`, and `state: "connected"` (or `"available"`).
2. **Build and sign for `iphoneos`**:
   - Ensure the app and UITest runner targets are signed with a valid Apple Development team and provisioning profile for the device.
3. **Run XCUITest via `xcodebuild`**:
   ```sh
   xcodebuild test \
     -project <Project>.xcodeproj \
     -scheme <Scheme> \
     -destination "platform=iOS,id=<DEVICE_ID>" \
     -only-testing:<UITestTarget> \
     -resultBundlePath <ProjectRelativeResultBundle>.xcresult
   ```
   *(Pass the CoreDevice / Xcode destination identifier only in an approved local or isolated CI session; do not commit `.xcresult` bundles or device identifiers.)*
4. **Verify app lifecycle with AppLoop**:
   - Install the signed `.app` with `apploop_physical_install` (`allowDevice: true`), launch with `apploop_physical_start`, verify via `apploop_physical_status`, and clean up with `apploop_physical_stop`.

## Known Limitations

- Requires macOS with Xcode Command Line Tools (`xcrun devicectl`, `xcrun vtool`, `codesign`) and an active `CoreDeviceService` XPC daemon; sandboxed environments without CoreDeviceService access return `COREDEVICE_UNAVAILABLE` (exit code `3`).
- `physical_status` reports only AppLoop-owned PIDs for the current project, not arbitrary user-launched processes.
- Live device interaction is not executed in offline unit tests; all unit tests use deterministic fake command runners.
