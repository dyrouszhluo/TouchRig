# 运行时与跨端场景

## 观测与调试

App 必须显式注册 Debug 通道。Swift 实现在技能的 `runtime/providers/runtime-kit`，Android 实现在 `runtime/providers/android-runtime`。业务数据、可用动作和 Mock 由该 App 注册。未接入时可检查启动和 UI，不能推断网络、登录或存储状态。注册事件和允许公开的字段适合放入证据，避免采集真实账号、凭据和完整请求体。

对处于 running 状态的 Input Lab 会话可执行下列操作。其他项目须以自己的注册表为准。

```sh
"$APPLOOP" --project "$PROJECT" session runtime "$SID" inspect
"$APPLOOP" --project "$PROJECT" session runtime "$SID" perform \
  --params '{"name":"login","args":{"alias":"demo-a"}}'
"$APPLOOP" --project "$PROJECT" session runtime "$SID" mock \
  --params '{"endpoint":"profile","outcome":"http-500"}'
"$APPLOOP" --project "$PROJECT" session runtime "$SID" perform --params '{"name":"fetch-profile"}'
"$APPLOOP" --project "$PROJECT" session runtime "$SID" reset
```

只在可重置的测试环境中写入、切换账号或重置。检查请求的业务结果、Mock 命中次数和事件。操作已送达也可能得到预期的业务错误。Android 对应入口为 `android runtime --serial "$SERIAL" --lease-id "$LEASE" --package "$PKG" --operation inspect --request-id "$(uuidgen)"`。两端均支持 `inspect`、`perform`、`mock` 和 `reset`。

## 相册和虚拟蓝牙

- `session gallery "$SID" @sample` 和 `@movie` 导入内置合成素材。项目素材使用相对于 `apploop/media/` 的路径。导入、App 获取权限、用户选中素材和 App 解码是各自独立的检查。
- `session gatt "$SID" inspect` 返回应用内的虚拟 GATT 状态。使用已接入的外设配置依次执行 advertise、scan、connect、read、write、subscribe、notify、disconnect 或 reset。验证订阅前后、断开后的错误和业务回调。虚拟外设无法证明系统蓝牙配对或射频行为。

## 两端使用同一组断言

用 `journey list` 核对场景来源。项目场景放在 `apploop/journeys/<name>.json`。每一步分别定义操作和期望，参考技能的 `runtime/examples/journeys/runtime-login.json`。用现有的目标显式指定一个或两个平台。

```sh
"$APPLOOP" --project "$PROJECT" journey run --name "$NAME" --request-id "$(uuidgen)" \
  --ios "{\"sessionId\":\"$SID\"}" \
  --android "{\"serial\":\"$SERIAL\",\"leaseId\":\"$LEASE\",\"package\":\"$PKG\"}"
```

内置示例需加 `--bundled --name runtime-login`，使用两端的 Lab。它会修改并重置业务状态。对照每端的通过数、失败步骤、清理和未执行项。App 的 reset 不会替你停止会话。

使用 `--bundled --name runtime-recovery` 检查 HTTP 500、超时、登录失效、重新登录与切换账号后的状态隔离。超时由 RuntimeKit 确定性返回。对随包 Lab 执行双端 CI 时加 `--include-recovery`，每端先验 35 项基础断言，再验 45 项恢复断言。
