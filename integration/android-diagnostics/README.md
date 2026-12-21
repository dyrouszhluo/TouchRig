# Android 诊断验收样例

此样例只有 Debug APK 声明故障入口。请使用 TouchRig 启动的自有模拟器。
构建复用 TouchRig Android Lab 的 Android Gradle Plugin 和 API 35，Java 代码无外部依赖。

在仓库根目录执行以下命令。将 `AVD` 设置成 `bin/apploop --json android avds` 返回的 AVD
名称。记下启动命令返回的 `serial` 和 `leaseId`，分别设置 `SERIAL` 和 `LEASE_ID`。

```sh
bin/apploop --project "$PWD" --json android build --path integration/android-diagnostics
bin/apploop --project "$PWD" --json android emulator-start --avd "$AVD"
bin/apploop --project "$PWD" --json android install \
  --serial "$SERIAL" --lease-id "$LEASE_ID" \
  --apk integration/android-diagnostics/app/build/outputs/apk/debug/app-debug.apk
```

每次验收都先创建一个新检查点，设置 `CHECKPOINT_ID` 为返回的 ID，然后启动对应的入口。
以下示例触发 Java 未捕获异常。

```sh
bin/apploop --project "$PWD" --json android diagnostics \
  --serial "$SERIAL" --lease-id "$LEASE_ID" --package dev.apploop.dx --checkpoint
bin/apploop --project "$PWD" --json android start \
  --serial "$SERIAL" --lease-id "$LEASE_ID" --component dev.apploop.dx/.JavaCrash
bin/apploop --project "$PWD" --json android diagnostics \
  --serial "$SERIAL" --lease-id "$LEASE_ID" --package dev.apploop.dx \
  --checkpoint-id "$CHECKPOINT_ID"
```

启动后故障异步发生。若首次查询早于故障记录，用同一检查点再次查询。

- `.JavaCrash` 在主线程抛出 `IllegalStateException`。期望 `javaCrash`，以及
  `java.lang.IllegalStateException`。报告不能包含合成异常消息。
- `.NativeCrash` 只给样例进程自身发送 `SIGABRT`。期望 `nativeCrash`，有信号记录时显示
  `SIGABRT`。
- `.AnrProbe` 在窗口显示后阻塞主线程 20 秒。在阻塞期间点按样例窗口，等待
  Android 报告输入超时，再查询新检查点。期望 `anr` 和 `inputDispatch`。
  如果使用无窗口模拟器，可在确认样例在前台后通过指定序列号的 SDK ADB 向窗口中心发送一次
  `input tap`，坐标按该模拟器的分辨率选择。

各入口之间可运行 `android stop --serial "$SERIAL" --lease-id "$LEASE_ID" --package dev.apploop.dx`。
验收结束后停止本次租约。

```sh
bin/apploop --project "$PWD" --json android emulator-stop --lease-id "$LEASE_ID"
```
