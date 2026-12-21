# RuntimeKit

RuntimeKit 为 iOS Simulator 的 Debug App 提供应用主动注册的日志、登录态、路由、存储观察和测试网络。Input Lab 注册了完整示例。SDK 使用 Foundation、CryptoKit 和 Network，目标可设置为 iOS 16 或更高版本。

## 接入 Debug App

1. 把 `RuntimeKit.swift` 和 `RuntimeBridge.swift` 加入 App target。为 Debug 配置设定 Swift Active Compilation Conditions `DEBUG`。接入代码也应放在 `#if DEBUG` 中。
2. 在主线程创建并保留一个 `RuntimeKit` 实例。先注册需要观察的字段和允许执行的测试动作，再调用 `try runtime.startIfEnabled()`。启动 App 时传入 `APPLOOP_RUNTIME=1` 以启用 RuntimeKit。通过 `simctl launch` 传环境变量时加上 `SIMCTL_CHILD_` 前缀。
3. 让被测业务通过显式注入的测试传输调用 `response(for:)`。对于超时和拒绝，按应用的错误分支处理。测试传输没有联网能力，接入层遇到拒绝时也应结束该请求。
4. 应用更新已注册的登录态、路由或存储后，可调用 `runtime.publish()` 主动推送完整快照。已注册的日志、测试网络计数和成功的测试操作会自动推送。结束调试时调用 `runtime.stop()` 停止传输。

### 独立观察点

下面的每个注册点可单独使用。示例变量由应用自己的测试业务逻辑维护。

```swift
runtime.registerLog("profile.loaded", fields: [
    "attempt": .integer,
    "source": .symbol(["fixture"]),
    "token": .redacted
])
runtime.log("profile.loaded", fields: ["attempt": .integer(1), "source": .symbol("fixture")])
```

```swift
runtime.observeLogin(aliases: ["demo-a", "demo-b"]) { (loginStatus, fixtureAlias) }
runtime.observeRoute(identifiers: ["home", "details"]) { currentRoute }
```

```swift
runtime.observeStorage("compactMode", as: .boolean) {
    .boolean(UserDefaults.standard.bool(forKey: "compactMode"))
}
```

```swift
runtime.registerEndpoint("profile", successBody: Data(#"{"name":"Demo"}"#.utf8))
runtime.registerAction("login", arguments: ["alias": ["demo-a", "demo-b"]]) { arguments in
    try fixtureSession.signIn(alias: arguments["alias"]!)
}
runtime.registerReset { fixtureSession.reset() }
```

日志仅接收已注册的事件和字段。已注册字段类型错误、符号不在允许列表中或字段规则为 `.redacted` 时，输出占位符 `[REDACTED]`。未通过类型或符号检查的存储值直接省略。注册者应使用固定测试代号、合成账号和安全计数，避免从账号、URL、日志文本或认证资料生成字段名及允许列表。登录状态可以更新为已过期并保留合成账号代号。未知代号和路由在快照中显示为 `null`。

测试动作的参数必须精确匹配已注册的参数名和固定值集合。抛出的错误映射为固定的 `ACTION_FAILED`，应用错误描述留在应用内。注册动作应保持同步且快速。网络超时在调用时立即返回确定性的超时结果。所有注册、观察、日志和调用都在主线程执行。

## Input Lab

开启 RuntimeKit 的 Input Lab 在应用标题下显示登录态、路由和最近一次资料读取的结果。Runtime 菜单也可手动触发登录、过期、路由和资料读取。使用一个运行中的 AppLoop 会话的 ID 从仓库根目录调用：

```sh
bin/apploop session runtime "$SESSION_ID" inspect --json
bin/apploop session runtime "$SESSION_ID" perform --params '{"name":"login","args":{"alias":"demo-a"}}' --json
bin/apploop session runtime "$SESSION_ID" mock --params '{"endpoint":"profile","outcome":"success"}' --json
bin/apploop session runtime "$SESSION_ID" perform --params '{"name":"fetch-profile"}' --json
```

把 Mock 结果改为 `http-500` 或 `timeout` 后重复资料读取，可以观察错误处理、日志以及 Mock 命中数。用 `clear` 清除 Mock 后读取会记录 `mock-miss`。执行 `expire` 后登录态会变为 `expired`，路由回到 `home`，资料读取动作返回 `ACTION_FAILED`。其余注册动作包括 `logout`、`switch-account`（接受 `alias`）和 `route`（接受 `home`、`profile` 或 `settings`）。

## 回环推送

已注册动作可将日志、网络和存储证据关联到会话时间线，使用方式见 [RuntimeKit 动作追踪](../../docs/runtime-traces.md)。

宿主可为启动的模拟器进程设置 `APPLOOP_STREAM_PORT`（十进制端口）和 `APPLOOP_STREAM_KEY`（本次会话独立的 64 位小写十六进制密钥）。启用推送时，SDK 从后台队列主动连接 `127.0.0.1`，完成双向 HMAC-SHA256 验证后推送状态，并通过同一连接接收测试操作。环境变量格式不合法时，启动会返回固定错误。密钥留在进程环境和内存中。

在同一应用中接入[相机和麦克风](../ios-camera/README.md)时，媒体中继独立使用 `APPLOOP_MEDIA_PORT` 和 `APPLOOP_MEDIA_TOKEN`。保留 `APPLOOP_STREAM_PORT` 与 `APPLOOP_STREAM_KEY` 给 RuntimeKit。只需要文件桥接时，同时省略这两个 RuntimeKit 参数。

每次连接或重连都会采集当前完整快照。在线时，每次 `publish()` 都会采集一份独立快照。待发送状态最多保留 16 份，溢出时丢弃最早的待发送状态，序号缺口可供宿主检测。连接断开时的最新状态会在重连后重新采集。基于后台定时器的心跳约每秒发送一次，主线程完成心跳探测后计数才会前进。

宿主每次只能提交一个操作。请求上限为 16 KiB，帧上限为 256 KiB。连接重试采用最长两秒的退避。已经接收过的变更请求 ID 在同一个 SDK 实例的生命周期内只能执行一次。变更 ID 集合达到 65,536 条时，SDK 拒绝新的变更请求。

## 文件桥接协议

启用 RuntimeKit 且两个推送环境变量均未配置时，使用文件桥接。

目录为 App 沙盒的 `Documents/AppLoopRuntime`。宿主在新进程启动前清理上次会话的桥接文件，启动后等待原子写入的 `ready.json`（`{"version":1}`）。

宿主串行操作，每次原子替换 `request.json` 并等待同一 ID 的 `response.json`。请求限制为 16 KiB。ID 是 32 位小写十六进制，应为每次新操作生成唯一值。进程内已处理 ID 会被忽略，响应写入失败会重试写入。重新启动时已存在的最后一个回执也会阻止相同 ID 再次执行。缺少有效 ID 或无法解码的请求不会产生回执。

| `action` | `params` |
| --- | --- |
| `inspect` | `{}` |
| `perform` | `{"name":"login","args":{"alias":"demo-a"}}`。无参数动作可省略 `args` |
| `mock` | `{"endpoint":"profile","outcome":"success"}`。支持 `success`、`http-500`、`timeout`、`clear` |
| `reset` | `{}`。执行应用的重置动作并清空 Mock、计数和日志 |

成功回执含 `id`、`ok: true` 和 `snapshot`。快照字段为：

- `login`（`status` 和 `alias`）、`route`、`storage`（注册的安全标量）。
- `network`（注册的端点及其 `outcome`、`hits`、`misses`）。未配置的端点每次请求都会产生未命中，未知端点直接拒绝。配置变更保留累计计数。
- `logs`（最近 100 条记录，含 `sequence`、`level`、`event` 和 `fields`）及 `actions`（注册的动作名）。

失败回执含 `id`、`ok: false` 和 `error`（固定 `code`、`message`）。错误代码包括 `INVALID_REQUEST`、`UNKNOWN_ACTION`、`UNKNOWN_ENDPOINT`、`INVALID_ARGUMENTS` 和 `ACTION_FAILED`。

## 验证

在装有 Xcode 和 Python 3 的 Mac 执行 `providers/runtime-kit/test.sh`。测试覆盖脱敏、注册操作、文件回执重试、双向验证、独立推送、主线程暂停时的心跳、重连、重复请求和停止传输。脚本也验证未启用 `DEBUG` 时 SDK 无法引用。测试使用临时目录、回环连接和合成数据。

`examples/input-lab/build.sh /absolute/path/InputLab.app` 编译 Debug 示例。设置 `CONFIGURATION=Release` 会编译省略 RuntimeKit 的示例。
