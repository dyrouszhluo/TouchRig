# Offline Android Gradle release check

From the repository root, run

```sh
python3 integration/delivery/gradle_release.py \
  --bundletool /absolute/path/to/bundletool-all.jar
```

Use a trusted standalone bundletool JAR and the scoped AppLoop Android
toolchain, or set `ANDROID_HOME`, `JAVA_HOME`, `GRADLE_HOME`, and
`GRADLE_USER_HOME` explicitly. The check requires SDK platform 35, build-tools
34.0.0, JDK 17, Gradle 8.11.1, and a Gradle dependency cache already populated
for the Lab. It copies `caches/modules-2` and the optional AppLoop Google
repository init script to a private Gradle home to preserve cached repository
identity.

The production `build_android` function runs real Gradle `clean bundleRelease`
with `--offline` against a temporary copy of Android Lab and the runtime
provider. In a checkout it selects Git-tracked paths. In an extracted
distribution it uses the same file exclusions as the Skill packager.
Use a reviewed checkout or a verified archive and a trusted cache. Gradle signs the App Bundle with a disposable key.
Production verification checks the archive contents, strict signature against a
public trust store, single signer, certificate pin, package ID, and non-debuggable
manifest. The check reports the verified size and certificate fingerprint and
removes its build, signing files, and cache copy on exit.
