# AppLoop Android Lab (`dev.apploop.androidlab`)

Debug-only sample Android app consuming `providers/android-runtime` in `src/debug` only.
Release builds compile against a no-op stub (`src/release`). The RuntimeKit dependency and the Internet permission for its loopback socket are declared only in Debug.

## Recreating the Activity

The sample keeps its model and Debug bridge in the same non-configuration instance. A density or orientation change replaces the screen and its render callback. The session, login, mocks and stream stay attached to the model. Finishing the Activity stops the bridge. Process death starts a new session.

The optional Android smoke test changes display density on its own disposable emulator, checks the new view bounds and the retained login, then checks that the stream has no gap and can still reset the app. It restores the density before releasing the emulator.

## Toolchain Requirements

- JDK 17
- Gradle 8.11.1 (no wrapper binaries are committed)
- Android Gradle Plugin 8.7.3
- Kotlin 2.0.21
- Android SDK `compileSdk = 35`, `minSdk = 26`, `targetSdk = 35`
- No third-party dependencies (Kotlin stdlib + Android platform + `org.json` only)

## Build Commands

From `examples/android-lab`:

```sh
# Build debug APK (includes debug-only RuntimeKit bridge)
gradle :app:assembleDebug

# Build release APK (excludes RuntimeKit and debug code)
gradle :app:assembleRelease
```

## Pure Kotlin JVM Tests (No Android SDK or JUnit)

From `providers/android-runtime`:

```sh
# Via Gradle
gradle :core:runRuntimeKitTests

# Or directly with kotlinc + java
kotlinc core/src/main/kotlin/dev/apploop/runtime/*.kt \
        core/src/test/kotlin/dev/apploop/runtime/*.kt \
        -include-runtime -d /tmp/runtime-kit-tests.jar
java -jar /tmp/runtime-kit-tests.jar
```

The JVM suite also exercises the live client on loopback, including authentication, distinct publications, heartbeat progress, reconnect, duplicate mutation rejection, and authenticated close.

## ADB Integration (Debug Build Only)

1. Install the debug APK:
   ```sh
   adb install -r app/build/outputs/apk/debug/app-debug.apk
   ```

2. Launch opted-in with `apploopRuntime=true`:
   ```sh
   adb shell am start -n dev.apploop.androidlab/.MainActivity --ez apploopRuntime true
   ```
   Without `--ez apploopRuntime true`, the bridge does not start or poll.

3. Check readiness (`version: 1`, `stream: 1`, and the app PID):
   ```sh
   adb exec-out run-as dev.apploop.androidlab cat files/AppLoopRuntime/ready.json
   ```

4. Send a request (32 lowercase hex `id`):
   ```sh
   printf '%s' '{"id":"0123456789abcdef0123456789abcdef","action":"inspect","params":{}}' \
     | adb shell run-as dev.apploop.androidlab sh -c 'cat > files/AppLoopRuntime/request.json.tmp && mv files/AppLoopRuntime/request.json.tmp files/AppLoopRuntime/request.json'
   ```

5. Read the atomic response:
   ```sh
   adb exec-out run-as dev.apploop.androidlab cat files/AppLoopRuntime/response.json
   ```

AppLoop sessions use the live stream by enrolling the opted-in Debug app through `adb reverse`. The login and logout buttons and profile fetch publish their registered state changes from the app. Stream enrollment and credential cleanup are handled by the session host.

### Supported Actions & Mocks

- `inspect`: `params: {}`
- `perform`:
  - `{"name":"login","args":{"alias":"demo-a"}}` (`demo-a` | `demo-b`)
  - `{"name":"switch-account","args":{"alias":"demo-b"}}` (`demo-a` | `demo-b`)
  - `{"name":"fetch-profile"}`
  - `{"name":"logout"}`
  - `{"name":"expire"}`
  - `{"name":"route","args":{"route":"profile"}}` (`home` | `profile` | `settings`)
- `mock`:
  - `{"endpoint":"profile","outcome":"success"}` (`success` | `timeout` | `http-500` | `clear`)
- `reset`: `params: {}`

## UI Resource IDs

- `dev.apploop.androidlab:id/loginButton`
- `dev.apploop.androidlab:id/profileButton`
- `dev.apploop.androidlab:id/logoutButton`
- `dev.apploop.androidlab:id/signedInIndicator` (visible iff `login.status == "signed-in"`)

## Known Limitations

- `adb exec-out run-as` requires a debuggable build (`assembleDebug`).
- The bridge polls the private mailbox and the optional stream enrollment file every 100 ms while the opted-in `MainActivity` is attached. Live state updates are published from app changes, with socket and heartbeat work on background threads.
- Request payload size is capped at 16,384 bytes; each 32-char lowercase hex `id` is executed at most once per process lifetime (plus the last persisted `response.json` id).
- No Gradle wrapper binaries (`gradle-wrapper.jar` / `gradlew`) are bundled; host must provide Gradle 8.11.1 and Android SDK 35.

## Hardware-free RuntimeKit journey

From the repository root, run `integration/android-jvm/run.sh` with Java 17
and `GRADLE_HOME` set to an installed Gradle 8.11.1 distribution. The check
uses that distribution's Kotlin compiler and JSON support with Python 3
and runs offline.

The Python journey runner loads the bundled `runtime-login` journey and
sends requests through the Python Android runtime host to a JVM process
running the same `AppModel`, Debug registrations, and `RuntimeKit` used in
the app. The harness supplies a local target and runs the host's file
exchange in a temporary directory. It verifies all 35 journey assertions,
the reset after cleanup, the expiry event, and rejection of an
unregistered alias without state changes.

This check covers the host file protocol and Kotlin business logic. Android
bridge lifecycle, ADB, APK packaging, and UI behavior require separate
Android validation.
