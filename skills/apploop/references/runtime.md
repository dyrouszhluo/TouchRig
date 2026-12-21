# 运行时与跨端场景

## 观测与调试

App 必须显式注册 Debug 通道。Swift 实现在技能的 `runtime/providers/runtime-kit`，Android 实现在 `runtime/providers/android-runtime`。业务数据、可用动作和 Mock 由该 App 注册。未接入时可检查启动和 UI，不能推断网络、登录或存储状态。注册事件和允许公开的字段适合放入证据，避免采集真实账号、凭据和完整请求体。

1. iOS 模拟器通过 `session start` 启动。Android 在指定目标上用 `android start --component "$PKG/.MainActivity" --stream`，或为已启用 RuntimeKit 的进程执行 `android stream --operation connect`。Android 操作都要带目标参数，stream 还要指定包名。
2. 动作前调用 `session stream "$SID" snapshot` 或 `android stream --serial "$SERIAL" --lease-id "$LEASE" --package "$PKG" --operation snapshot`。MCP 对应 `apploop_session_stream` 和 `apploop_android_stream`。仅在 `freshness=fresh` 时记录 `seq` 和 `processInstance`。旧版应用使用 `runtime inspect`。
3. 操作后用原游标执行 `wait --after "$SEQ" --process-instance "$INSTANCE" --where '{"login.status":"signed-in"}' --timeout-ms 5000`。Android 用 `--operation wait`。要求 `matched=true`、`gap=false`、`freshness=fresh`，再读当前快照并核对界面。条件可能只短暂成立。超时或数据过期时记录证据，不能推定崩溃。
4. 用 `changes` 按 `nextCursor` 翻页。返回缺口时重新取快照，原过程标为证据不全。写入回执丢失时先核对业务结果，避免换 ID 重发。结束时释放自己创建的会话和连接。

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

只在可重置的测试环境中写入、切换账号或重置。检查请求的业务结果、Mock 命中次数和事件。操作已送达也可能得到预期的业务错误。Android 对应入口为 `android runtime --serial "$SERIAL" --lease-id "$LEASE" --package "$PKG" --operation inspect --request-id "$(python3 -c 'import uuid; print(uuid.uuid4().hex)')"`。两端均支持 `inspect`、`perform`、`mock` 和 `reset`。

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
