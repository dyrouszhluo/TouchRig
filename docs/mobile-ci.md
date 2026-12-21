# Real mobile acceptance in local CI

Run the bundled `runtime-login` journey on a fresh iOS simulator session and a
fresh, AppLoop-owned Android emulator. Both use the same explicit project.
Run one acceptance job at a time on each Mac.

## Host setup

- Python 3.9 or later and full Xcode with an installed iPhone Simulator runtime.
- Android SDK Platform-Tools, Android Emulator, and an AVD whose system image
  matches the Mac’s architecture. The image must support Android Lab's minimum
  API level of 26. Set `ANDROID_HOME` if the SDK is outside its default macOS location.
- To build Android Lab, install JDK 17, Gradle 8.11.1 on `PATH` or in the [scoped toolchain](gradle.md), and Android SDK 35
  with the corresponding build tools. The project must contain
  `examples/android-lab` and its source dependencies. Populate Gradle’s dependency
  cache before using `--offline`.

From the checkout root, run:

```sh
ci/check-mobile.sh --project "$PWD" --avd Pixel_CI --output-dir ci-out/mobile
```

Set `APPLOOP` to the absolute path of a packaged Skill’s `scripts/apploop` to
verify that launcher. The default launcher is the checkout’s `bin/apploop`.
Pass `--apk examples/android-lab/app/build/outputs/apk/debug/app-debug.apk`
to use an already-built Android Lab Debug APK under the same project.
For a single-platform check, use `--ios-only` without Android options, or
`--android-only --avd Pixel_CI`. The other platform is reported as skipped.

## Checks and cleanup

The runner starts the bundled iOS Input Lab session and prepares Android Lab.
On Android it waits for the login control, taps it by resource ID, and waits
for the signed-in indicator. It then runs the unchanged bundled journey in
parallel across the ready platforms, issuing one explicit target per CLI
invocation. Each target must return nine steps, 35 passed assertions and a
confirmed RuntimeKit reset. If a platform fails to start, the other platform
still runs its checks.

Each invocation uses fresh request IDs and a private AppLoop home. On exit,
including ordinary interrupt and termination signals, it requests cleanup of
its simulator session and emulator lease and verifies completion. A pending
device creation may first finish so the runner can collect the lease or
session ID. There is no existing-device selection. If cleanup fails, the
runner retains the private state in an `apploop-mobile-*` directory under the
system temporary directory for local recovery.

## Recovery checks

Add `--include-recovery` to run `runtime-recovery` after the default journey
on each platform which passed it. Each target is reused with a fresh request,
an initial runtime reset and a final reset. A passing extended run requires
another 11 steps and 45 assertions per platform. The extra `recovery` object
in each target reports these separately. The corresponding JUnit stage fails
if a step or reset fails. On an assertion failure, `failedStep` gives the
one-based index in the bundled journey.

## Reports

Publish `mobile.json` and `mobile.junit.xml` from the output directory. The
reports contain per-platform stage results, symbolic error codes, and aggregate
journey assertions. Provider messages, request and target IDs, host paths,
screenshots and RuntimeKit snapshots are excluded.

Exit status `0` means all selected platforms passed including cleanup. Status
`1` means a check or cleanup failed. Argument errors return `2`. On cancellation
the runner writes reports and returns `128 + signal` after cleanup attempts.
