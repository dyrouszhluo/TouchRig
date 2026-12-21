# 设备与项目

`devices list` 汇总本机可用设备、离线原因与能力。Studio 的“添加设备”菜单可将外部目标放到画布。移除卡片仅更改布局。进行设备操作前核对平台、目标与归属。单帧预览可能含个人信息，仅在授权范围内读取，不将 base64 回显给用户。

## Android

```sh
"$APPLOOP" --project "$PROJECT" android doctor --path "$GRADLE_PROJECT"
"$APPLOOP" --project "$PROJECT" android build --path "$GRADLE_PROJECT"
"$APPLOOP" --project "$PROJECT" android avds
"$APPLOOP" --project "$PROJECT" android emulator-start --avd "$AVD"
```

`GRADLE_PROJECT` 是项目内相对目录。检查 `readyForBuild`，构建后取 `apkPath`、`apkSha256`。已有依赖缓存时可传 `--offline`。隔离模拟器返回 `serial` 和 `leaseId`，记为 `SERIAL`、`LEASE`。连接中断后先查 `android devices` 恢复本项目拥有的租约，避免重复启动。

```sh
"$APPLOOP" --project "$PROJECT" android install --serial "$SERIAL" --lease-id "$LEASE" --apk "$APK"
"$APPLOOP" --project "$PROJECT" android start --serial "$SERIAL" --lease-id "$LEASE" --component "$COMPONENT" --runtime
"$APPLOOP" --project "$PROJECT" android wait --serial "$SERIAL" --lease-id "$LEASE" --resource-id "$RESOURCE"
"$APPLOOP" --project "$PROJECT" android tap --serial "$SERIAL" --lease-id "$LEASE" --resource-id "$RESOURCE"
"$APPLOOP" --project "$PROJECT" android stop --serial "$SERIAL" --lease-id "$LEASE" --package "$PKG"
"$APPLOOP" --project "$PROJECT" android emulator-stop --lease-id "$LEASE"
```

`--runtime` 仅用于已集成 Debug 通道、需要业务观测的 App。用实际的组件名和资源 ID，执行点击后另行断言。回收本次创建的模拟器后核对 `cleanup`。已有设备只能显式选择序列号并在获得授权后逐次传 `--allow-device`，不调用模拟器回收。

## iOS 真机

先查 `physical devices`，只接受可用的真实 iOS 设备。按实际操作查看 `physical install|start|status|stop|test --help`。需要受信任的已配对设备、开发者模式、有效签名和设备授权。安装仅使用目标项目的设备构建，记录启动返回的 PID，停止前核对仍是同一进程。执行实机测试时显式选择 `--device`、`--path`、`--scheme`、`--test-plan`、`--allow-device`，确认非零用例实际执行。缺席或跳过的硬件检查保留为未验证。
