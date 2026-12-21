# Android Gradle Build Tools

AppLoop provides two Android Gradle tools in `apploop/android_build.py`:

- `apploop_android_doctor`: checks local Android toolchain readiness (project `gradlew`, `gradle` on `PATH`, JDK, Android SDK, `adb`, and `emulator`). Optional tools may be absent without failing.
- `apploop_android_build`: builds a **Debug** APK using a project-relative executable `gradlew` (or `gradle` on `PATH`) with bounded timeout and process-group cleanup.

## Tool Invocation Examples

### Preflight Check (`apploop_android_doctor`)

```json
{
  "tool": "apploop_android_doctor",
  "arguments": {
    "path": "."
  }
}
```

### Build Default `:app` Module (`apploop_android_build`)

```json
{
  "tool": "apploop_android_build",
  "arguments": {}
}
```

### Selecting a Module, Flavor, Subdirectory, and Offline Mode

Pass `module` with or without a leading colon (for example `"app"`, `":app"`, or `":feature:demo"`). If `flavor` is provided, the build type is still constrained to `Debug` (for example `":feature:demo:assembleStagingDebug"`).

```json
{
  "tool": "apploop_android_build",
  "arguments": {
    "path": "android",
    "module": ":feature:demo",
    "flavor": "staging",
    "offline": true,
    "timeoutSeconds": 300
  }
}
```

Example response:

```json
{
  "status": "ok",
  "path": "android",
  "module": ":feature:demo",
  "flavor": "staging",
  "buildType": "debug",
  "task": ":feature:demo:assembleStagingDebug",
  "offline": true,
  "gradleSource": "wrapper",
  "toolVersion": "8.9",
  "apkPath": "android/feature/demo/build/outputs/apk/staging/debug/demo-staging-debug.apk",
  "apkSizeBytes": 4194304,
  "apkSha256": "...",
  "durationMs": 12450
}
```

## Safety & Error Codes

- Only constrained Debug assemble tasks are invoked; generic Gradle tasks and Release builds are rejected.
- `path` and the resulting `apkPath` must remain project-relative with no `..` traversal or symlinks.
- User build files are never modified; standard non-interactive flags (`--no-daemon`, `--console=plain`, `--warning-mode=none`, optional `--offline`) are used.
- Diagnostics redact URLs, credentials, and host absolute paths.

| Code | Exit | Meaning |
|---|---|---|
| `INVALID_ARGUMENT` | 2 | Invalid path, module, flavor, offline flag, or timeout |
| `GRADLE_UNAVAILABLE` | 3 | Missing or non-executable `gradlew` and no `gradle` on `PATH` |
| `GRADLE_TIMEOUT` | 4 | Build exceeded `timeoutSeconds` (process group terminated) |
| `GRADLE_BUILD_FAILED` | 4 | Gradle exited non-zero |
| `STALE_ARTIFACT` | 4 | Existing Debug APK was not updated by this build |
| `APK_NOT_FOUND` | 4 | Build succeeded but no Debug APK was found |
| `INVALID_ARTIFACT_PATH` | 4 | APK path traversed a symlink or escaped the project |

## AppLoop 专用工具链

默认尊重当前环境的 Android SDK、JDK 和项目 Gradle Wrapper。如果 Mac 上有独立的 AppLoop 工具链，可以让 CLI、Studio 和 MCP 在相同的子进程环境中找到它。无需修改 shell 配置。独立目录采用以下布局。

```text
~/.apploop/toolchains/android/
    active-gradle       # 仅一行目录名，例如 gradle-8.11.1
    gradle-8.11.1/bin/gradle
    gradle-home/
    jdk/Contents/Home/
    sdk/
    user/avd/
```

该目录和标记文件必须由当前用户持有，组和其他用户都不能写入。标记文件不执行任何命令。项目目录中的同名文件不生效。显式的 `ANDROID_HOME`、`ANDROID_SDK_ROOT` 或 `APPLOOP_ANDROID_TOOLCHAIN=system` 关闭此发现机制。已有的 `JAVA_HOME`、`ANDROID_AVD_HOME` 和 `GRADLE_USER_HOME` 保留。选择顺序为项目 Wrapper、PATH 上的 Gradle、GRADLE_HOME。SDK、JDK、Gradle、本地缓存和 AVD 都不随 Skill 分发。

运行 `bin/apploop android doctor --path examples/android-lab` 查看构建就绪状态。`readyForBuild` 反映工具能否检测到，实际依赖解析、目标平台和构建结果由 `android build` 验证。构建会传入 `--rerun-tasks`，以便重复运行时也检查本次生成的 APK，避免复用上一次未更新的文件。仅在已缓存对应依赖后使用 `--offline`。
