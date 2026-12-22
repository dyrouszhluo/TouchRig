# 3.0 · 让 Agent 等到业务状态发生变化

适用于已接入新版 RuntimeKit 的 iOS 模拟器和 Android Debug 应用。以「点完登录，页面是不是已经切换」为例，在点击之前保存快照，点击后等待登录态，再核对当前页面与可见控件。单看设备在线或操作返回成功，都无法证明业务完成。

```mermaid
sequenceDiagram
    participant C as Agent / CI
    participant H as TouchRig
    participant A as Debug App
    A->>H: 建立连接，推送已注册状态
    C->>H: 读取快照，记录进程和序号
    C->>H: 点击登录
    H->>A: 执行操作一次
    A->>H: 推送登录结果
    C->>H: 等待登录条件，允许读取刚才发生的变化
    H-->>C: 返回命中序号或指出缺口
    C->>H: 核对最终页面、数据与控件
```

## 接入应用

| 平台 | 应用接入 | 启动和关闭 |
| --- | --- | --- |
| iOS Simulator | 按 [Swift 示例](../providers/runtime-kit/README.md) 同时更新两个 Swift 文件。在 Debug 入口注册字段和动作，调用 `startIfEnabled()` 并持有实例。 | `session start` 启动独立的模拟器，自动配置本机连接。结束时 `session stop "$SID"`，等待清理完成。 |
| Android | 按 [Kotlin 示例](../providers/android-runtime/README.md) 引入 Debug 依赖和 Debug 网络权限。可参考 [Android Lab](../examples/android-lab)。 | 指定目标执行 `android start --stream`，或向已用 `--runtime` 启动的新版 SDK 发送 `connect`。用 `disconnect` 只断开桥，停止应用或回收租约时也会断开。 |

注册登录、路由、计数、合成账号和 Mock。业务代码在页面切换或数据提交后调用 `runtime.publish()` 或 `kit.publish()`。已注册的日志、测试网络命中和成功的调试动作会主动发送状态。读取持久化结果时，建议分开注册内存计数和存储读回值，再用 [冷启动](ios-smoke.md) 验证新进程确实读到了数据。

旧 Swift 应用继续使用 `session runtime "$SID" inspect`。旧 Android 应用用 `android start --runtime`，然后使用原有的 `android runtime`。不要为旧 SDK 强制指定 `--stream`。没有注册的业务数据不会出现在状态里。iOS 真机暂不支持此通道。

旧版 iOS SDK 会用新文件替换上一次回执。从 3.3.4 起，如果读取时恰好发生替换，TouchRig 会在原来的时限内读取新文件，只接受本次请求的回执。超时仍返回 `SDK_NO_RECEIPT`，不会重新执行操作。此时请先检查实际状态，避免重复提交。

### 在同一台模拟器上调试音视频

从 3.3.2 起，iOS 媒体中继和 RuntimeKit 使用不同的本地连接。`session start` 会分别配置这两条连接。启用输入时，同时核对应用收到的帧数和音频包数，以及业务状态是否更新。媒体源已启动不代表应用已经收到数据。[联合复验](../integration/p2/README.md)使用合成输入，无需打开本机传感器。

## 操作示例

以下示例使用随包的可重置 Lab。命令在项目根目录执行，变量取自刚创建的测试会话或租约。真实项目需换成自己的目标、控件和字段。

```sh
# iOS Input Lab，SID 来自 session start --demo 返回的 session.id
bin/apploop --json session stream "$SID" snapshot
# 从上一步取 seq 和 processInstance，分别赋给 SEQ 和 INSTANCE
bin/apploop --json session runtime "$SID" perform --params '{"name":"login","args":{"alias":"demo-a"}}'
bin/apploop --json session stream "$SID" wait --after "$SEQ" --process-instance "$INSTANCE" \
  --where '{"login.status":"signed-in"}' --timeout-ms 3000
bin/apploop --json session stream "$SID" changes --after "$SEQ" --process-instance "$INSTANCE"
bin/apploop --json session stream "$SID" snapshot
```

```sh
# Android Lab 已在测试租约上安装。SERIAL 和 LEASE 来自 android emulator-start
PKG=dev.apploop.androidlab
bin/apploop --json android start --serial "$SERIAL" --lease-id "$LEASE" --component "$PKG/.MainActivity" --stream
bin/apploop --json android stream --serial "$SERIAL" --lease-id "$LEASE" --package "$PKG" --operation snapshot
# 使用上一步 Android 进程自己的 SEQ 和 INSTANCE
bin/apploop --json android tap --serial "$SERIAL" --lease-id "$LEASE" --resource-id "$PKG:id/loginButton"
bin/apploop --json android stream --serial "$SERIAL" --lease-id "$LEASE" --package "$PKG" \
  --operation wait --after "$SEQ" --process-instance "$INSTANCE" --where '{"login.status":"signed-in"}'
bin/apploop --json android wait --serial "$SERIAL" --lease-id "$LEASE" --resource-id "$PKG:id/signedInIndicator"
bin/apploop --json android stream --serial "$SERIAL" --lease-id "$LEASE" --package "$PKG" --operation disconnect
bin/apploop --json android emulator-stop --lease-id "$LEASE"
```

MCP 暴露 `apploop_session_stream` 和 `apploop_android_stream`，分别在 `ios` 和 `android` 分组。字段用 `sessionId`、`leaseId`、`processInstance`、`timeoutMs` 等形式。所有读取都可独立调用。多个读者持有各自的游标，挂起的等待不占用设备写入通道。同一个顺序处理的 MCP 客户端可先做动作再等待，按动作前的游标读取。

## 如何判断结果

| 操作 | 读什么 | 下一步 |
| --- | --- | --- |
| `status` | 连接状态、主线程探针和序号 | `waiting` 仍在等首次连接，`legacy` 可手动查询，`stale` 表示进度过期。连接断开或变慢本身不能证明崩溃。 |
| `snapshot` | 最后一次收到的全量状态和 `ageMs` | `freshness=fresh` 表示近期收到心跳且主线程有进展。快照可以更早，业务未变化时无需重复发送。 |
| `changes` | `after` 之后发生变化的顶层字段，每页最多 20 条 | 按顶层字段整体替换。下一页用 `nextCursor`，不要跳到最新 `seq`。 |
| `wait` | `after` 之后的某个状态是否与单个条件相等，最多等 5 秒 | 同时检查 `matched=true`、`gap=false` 和 `freshness=fresh`。命中可能只持续一瞬，需要最终状态时再读快照。 |

可等待 `route`、`login.status`、`login.alias`、`storage.<字段>` 和 `network.<端点>.hits/misses/outcome`。值须为已注册的短标识、整数或布尔值。等待需要同时提供 `after` 和 `processInstance`。例如 `{"storage.learned":1}` 表示在后续状态里读到了 1，判断“从 0 增到 1”还需核对起点。

主机按连接保留最近 64 份状态，合计约 2 MiB 上限。进程更换、断线重连、序号跳跃或历史淘汰时，`changes` 对失效游标返回 `gap=true` 和当前快照，`wait` 不会把缺失的变化判为成功。按新快照重新取游标。若原操作必须可追溯，使用可重置环境重新跑。单独查看 `status` 或 `snapshot` 时，`gap` 表示早期历史不全，具体游标是否可用由 `changes` 或 `wait` 判断。

## 连接边界

- 由 Mac 持有会话和回环监听器。SDK 主动连接，双方验证会话密钥、应用与进程。Android 由 ADB 建立独立的 `reverse` 规则，配置通过应用私有目录交付并消费。不会开启通用 SOCKS 代理。
- Android 连接有效期 20 分钟，过期后可重新连接。操作已有设备需显式给出序列号和 `--allow-device`。Studio 在选中的 iOS 会话和项目租用的 Android 模拟器上显示实时登录、页面与存储字段。Android 有多个已连接应用时，需选择要查看的包。已有设备只显示连接摘要。画面刷新和状态更新相互独立。
- 推送历史保存在内存中。已执行动作的脱敏回执仍按原有机制保存。复用同一请求 ID 可取已确认回执。收到结果未知时，先核实业务变化，不要换一个 ID 自动重发。
- `tools/check-host.sh` 验证接口、断线、过期和旧版兼容。真实 Android Emulator 的 [可选测试](android.md#debug-runtimekit) 覆盖启动、点击、断开、重连和进程更换。[双端演示](../integration/studio/mobile.md) 可验收画布与业务断言。
