# Local Android APK inspection

Run from the repository root with already-built `examples/android-lab` outputs.
Use its unsigned release APK and its SDK-signed debug APK, both with package ID
`dev.apploop.androidlab`. The check uses the scoped AppLoop toolchain or explicit `ANDROID_HOME` and
`JAVA_HOME` settings. It requires Android build-tools 34.0.0.

```sh
python3 integration/delivery/android_check.py \
  --release-apk examples/android-lab/app/build/outputs/apk/release/app-release-unsigned.apk \
  --debug-apk examples/android-lab/app/build/outputs/apk/debug/app-debug.apk
```

The script aligns and signs a copy of the release APK with a disposable local
certificate. A fixture launcher supplies the APK to the production
`build_android` inspection path, which scans the archive and calls SDK
`apksigner` and `aapt2`. The three checks cover acceptance with the correct
certificate pin, rejection with a wrong pin, and rejection of the debuggable Lab APK containing the actual RuntimeKit bridge.
The script reports the check count and removes its temporary files on exit.
It runs offline and requires only the APK files and local toolchain.

## Android App Bundle

Also build `:app:bundleRelease` and obtain a trusted standalone
[bundletool JAR](https://developer.android.com/tools/bundletool). Add the
following options to the command above.

```sh
--release-aab examples/android-lab/app/build/outputs/bundle/release/app-release.aab \
--bundletool /absolute/path/to/bundletool-all.jar
```

The extra checks sign a copy of the App Bundle, create an isolated trust store
containing only disposable public certificates and exercise strict
`jarsigner`, `keytool`, manifest and certificate pin checks. A wrong pin and a second
trusted signer must both be rejected. All operations stay local.

For a fresh offline build and disposable Gradle signing, use the [Gradle Release check](gradle-release.md).
