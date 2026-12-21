# RuntimeKit 动作追踪

已认证的 RuntimeKit 流执行注册动作时，SDK 将 Worker 为本次动作分配的 ID 写入日志记录的可选顶层 `traceId`。时间线可据此将日志作为 `explicit` 证据关联到动作。日志字段仍按注册规则投影。普通 UI 触发、文件桥接和旧版 SDK 的日志可以继续进入时间线，同进程的时间窗口内可提供 `inferred` 证据。

## 异步回调

注册动作应及时返回。在发起异步工作前捕获 `captureTrace()`，回到 Swift 主 Actor 或 Android RuntimeKit 所在线程后，用 `withTrace` 包住对应回调同步执行的日志和存储观察。上下文只供创建它的 RuntimeKit 实例使用，回调结束时恢复之前的上下文。每个异步边界可以捕获并显式传递上下文。

```swift
runtime.registerAction("refresh-profile") { _ in
    let trace = runtime.captureTrace()
    DispatchQueue.main.async {
        runtime.withTrace(trace) {
            runtime.log("profile.refreshed")
        }
    }
}
```

```kotlin
kit.registerAction("refresh-profile") {
    val trace = kit.captureTrace()
    mainHandler.post {
        kit.withTrace(trace) {
            kit.log("profile.refreshed")
        }
    }
}
```

两段示例都要求启动桥接前通过 `registerLog` 注册 `profile.refreshed`。Swift 接入代码置于 `#if DEBUG` 内，Android 在 Debug 源集接入并使用 `debugImplementation`。

## 网络和存储

对 `registerEndpoint` 登记的固定端点，发起应用自己的请求前调用 `beginNetwork`，从响应、错误和取消分支之一调用 `finishNetwork`。该观察对象记录开始时的上下文，完成回调可以直接使用它。Input Lab 和 Android Lab 的 `fetch-profile` 动作使用这组 API 观察 Mock 命中和未命中。

| 事件 | 字段 |
| --- | --- |
| `network.request.started` | `endpoint` |
| `network.request.completed` | `endpoint`、`statusClass`、`latencyMs`、`retries`、`cancelled`、`mockMatched` |

Swift 可传 `.httpStatus(status)`、`.transportFailure` 或 `.cancelled`。Kotlin 对应 `RuntimeNetworkCompletion.HttpStatus(status)`、`TransportFailure` 和 `Cancelled`。`statusClass` 为 `1xx` 至 `5xx` 或 `none`，`latencyMs` 使用单调时钟且上限为 3,600,000，`retries` 限制在 0 至 100。`mockMatched` 表示命中了一个已配置的测试响应，模拟超时也可命中。SDK 只记录公共端点符号和这些标量。

通过 `observeStorage` 注册固定字段后，在写入确实完成或确定失败时调用 `recordStorage`。实际读取持久层后，可报告读回是否符合预期。初始化时从内存读取到当前值可作为状态观察，持久化结果应来自实际写入回执或读取路径。

| 观察 | Swift | Kotlin `RuntimeStorageObservation` | 事件 |
| --- | --- | --- | --- |
| 写入成功 | `.saveSucceeded` | `SaveSucceeded` | `storage.save.succeeded` |
| 写入失败 | `.saveFailed` | `SaveFailed` | `storage.save.failed` |
| 实际读回 | `.readback(matched: actual == expected)` | `Readback(matched = actual == expected)` | `storage.readback` |

三个事件都包含固定符号 `storageKey`，读回事件另外包含 `matched`。例如 Swift 调用 `runtime.recordStorage("compactMode", .saveSucceeded)`，Kotlin 调用 `kit.recordStorage("compactMode", RuntimeStorageObservation.SaveSucceeded)`。跨进程的冷启动读回会生成自己的日志证据，可在该进程的注册测试动作中触发并关联到那次动作。

## 验证

- Swift 在仓库根目录运行 `providers/runtime-kit/test.sh`，验证文件桥接、回环流及 Release 排除。
- Kotlin 在 `providers/android-runtime` 下运行 `gradle :core:runRuntimeKitTests`，使用 JVM 和本机回环连接。
- 宿主在仓库根目录运行 `python3 -m unittest tests.test_runtime_stream`，验证日志投影和可选 `traceId`。
