# AppLoop Android Runtime (`providers/android-runtime`)

Debug-only Kotlin RuntimeKit and Android file bridge matching the AppLoop RuntimeKit v1 protocol.

## Modules

- `:core` — Pure Kotlin (`dev.apploop.runtime.RuntimeKit`), zero `android.*` imports, standalone JVM tests via `RuntimeKitTestMain.kt` using `check()` (no JUnit).
- `:android` — Android library (`dev.apploop.runtime.android.AndroidRuntimeBridge`) using `org.json` and `Handler(Looper.getMainLooper())`, activated only when launched with Intent boolean extra `apploopRuntime=true`.

See `examples/android-lab/README.md` for full build, test, and `adb` integration commands.
