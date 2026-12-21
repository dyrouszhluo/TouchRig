# Simulator Conditional Compilation (`conditions`)

iOS apps frequently wrap hardware-adjacent features (camera, Bluetooth, push, biometrics) in `#if !targetEnvironment(simulator)` or `#if !TARGET_OS_SIMULATOR`, which omits that code from Simulator builds. AppLoop provides a read-only scanner (`apploop_conditions_scan`) and an explicit, project-level opt-in flag (`APPLOOP_SIMULATOR_BRIDGE`) for Debug Simulator builds only.

AppLoop never rewrites source files or modifies system runtimes.

## 1. Scan Simulator Guards

Run `conditions_scan` (optionally scoped to a project-relative directory via `path`) to locate simulator conditionals across Swift (`.swift`) and Objective-C/C (`.m`, `.mm`, `.h`, `.c`, `.cpp`, `.hpp`) files:

- Only regular, non-symlink files inside the project root are scanned.
- Respects file size (`512 KiB`), file count (`1000`), and finding count (`500`) caps.
- Returns structured metadata only (`file`, `line`, `language`, `directive`, `kind`, `polarity`, `hasBridge`) — never raw source lines or macro bodies.

## 2. Explicit Opt-In Config

To enable `APPLOOP_SIMULATOR_BRIDGE` during AppLoop's Debug Simulator builds, create `apploop/simulator.json` in the project root:

```json
{
  "version": 1,
  "enableBridge": true
}
```

Validation is fail-closed:
- `apploop/` and `apploop/simulator.json` must not be symlinks.
- Only `version` (integer `1`) and `enableBridge` (boolean) are allowed; unknown keys or wrong types fail the build with exit code `2`.
- When absent or `enableBridge` is `false`, `xcodebuild` arguments are completely unchanged.
- Flags are injected using inherited build settings (`OTHER_SWIFT_FLAGS=$(inherited) -D APPLOOP_SIMULATOR_BRIDGE` and `OTHER_CFLAGS=$(inherited) -D APPLOOP_SIMULATOR_BRIDGE`) strictly for `Debug` + `iphonesimulator` builds — never `Release` or device builds.

## 3. Adapting an iOS App

Update negated simulator guards where your app wants to compile feature code against AppLoop's simulator bridge:

### Swift

```swift
// Before
#if !targetEnvironment(simulator)
import FeatureCamera
#endif

// After
#if !targetEnvironment(simulator) || APPLOOP_SIMULATOR_BRIDGE
import FeatureCamera
#endif
```

### Objective-C

```objc
// Before
#if !TARGET_OS_SIMULATOR
#import "FeatureCamera.h"
#endif

// After
#if !TARGET_OS_SIMULATOR || defined(APPLOOP_SIMULATOR_BRIDGE)
#import "FeatureCamera.h"
#endif
```

## 4. Minimal Probe Example

Verify the flag locally with `swiftc` or `clang` before wiring a full scheme:

```swift
// probe.swift
#if !targetEnvironment(simulator) || APPLOOP_SIMULATOR_BRIDGE
let bridgeActive = true
#endif
```

```sh
swiftc -typecheck -D APPLOOP_SIMULATOR_BRIDGE probe.swift
```
