# AppLoop Android Runtime (`providers/android-runtime`)

Debug-only Kotlin RuntimeKit with the AppLoop v1 file mailbox and authenticated live stream.

## Modules

- `:core` contains `RuntimeKit` registrations, snapshots, and the loopback TCP client. Its standalone JVM tests use `check()` without JUnit.
- `:android` provides `AndroidRuntimeBridge`, Android JSON encoding, and dispatch to the main thread. It activates in a debuggable app launched with the Intent boolean extra `apploopRuntime=true`.

## App integration

Use `debugImplementation` for the Android bridge and declare `android.permission.INTERNET` in the app's Debug manifest. Register allowlisted observations, actions, log events, and mock endpoints before starting the bridge. Use RuntimeKit APIs and the registered app state on the main thread. Call `kit.publish()` after changing registered state when the change has no RuntimeKit operation or event. RuntimeKit automatically publishes registered logs, registered network hits and misses, and successful mutations. Each publication captures a full snapshot at the call site while the stream is active.

See [RuntimeKit action traces](../../docs/runtime-traces.md) for registering evidence and carrying action context into callbacks.

Stop the bridge when the Activity detaches. Pass `retainStreamConfiguration = true` when the Activity is recreating for a configuration change, then start the replacement bridge with the same opted-in Intent. Its new connection keeps the process instance and continues the snapshot and log sequences, authenticates with a fresh nonce, and sends the replacement Activity's current state. Socket I/O, heartbeat transmission, and reconnect backoff run on background threads. Apply app-specific state retention separately if the Activity model must persist across recreation.

## Host enrollment

The ready marker in private `files/AppLoopRuntime/ready.json` includes `version: 1`, `stream: 1`, and the current `pid`. The host installs `adb reverse` for its lease and atomically renames a private configuration file to `files/AppLoopRuntime/stream.json`. The bridge claims and deletes that file once, then connects to the declared port at device loopback `127.0.0.1`. It authenticates each connection with HMAC-SHA256 before sending state or accepting requests. A new configuration replaces the previous in-memory configuration. A dropped connection retries with bounded backoff and sends a fresh full snapshot. An authenticated `close` ends the lease until another configuration arrives.

During streaming, snapshots use a bounded queue. If the writer falls behind, older queued snapshots are discarded and their sequence numbers expose the gap. The stream accepts the same registered `inspect`, `perform`, `mock`, and `reset` operations as the mailbox. Streaming mutation IDs are rejected on repeat, including after reconnect. The file mailbox is available to opted-in launches without a stream configuration.

See `examples/android-lab/README.md` for full build, test, and `adb` integration commands.
