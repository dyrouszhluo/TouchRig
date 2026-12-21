# 现场时间线

时间线归属单个 Session Worker 的私有目录。Worker 记录控制动作、RuntimeKit 推送、调试器状态和生命周期。每个读者持有独立游标。游标按宿主收到证据的次序递增，`runtimeSeq` 由 SDK 分配，只在对应 `processInstance` 内有效。事件的 `ts` 是宿主接收时的 Unix 毫秒时间。

## 从一次操作开始

```sh
bin/apploop --json session timeline "$SID" list --after 0
bin/apploop --json session timeline "$SID" explain --action-id "$ACTION_ID"
bin/apploop --json session timeline "$SID" incident
bin/apploop --json android timeline --serial "$SERIAL" --lease-id "$LEASE_ID" \
  --package "$PACKAGE" --operation explain --action-id "$ACTION_ID"
```

iOS 取会话操作返回的 `actionId`。Android 在连接 Debug 流后，已关联应用的资源 ID 点击与 RuntimeKit 动作也返回该字段。离线查询保留原租约、包名和项目路径，无需重新启动 App。CLI 和 MCP 的单页上限为 100 条。

## Worker API

`apploop.timeline.Timeline(directory)` 接受单会话或连接目录。一个 Worker 写入时，可以有多个进程调用 `apploop.timeline.read(directory, operation, args)`。目录按需以 `0700` 创建，时间线检查点为 `0600` 的 `timeline.json`。

- `begin(action, args)` 返回宿主分配的 32 位十六进制 `actionId`。用同一个 ID 调用 `finish(actionId, ok=True)` 或 `finish(actionId, ok=False, code=...)`，可以跨线程调用。应在每个实际执行的动作前后记录边界，已缓存的重试回执可复用原 ID。
- `observe(seq, process_instance, snapshot, gap=False)` 接收与序号对应的 RuntimeKit 公开快照。连接重同步时传入 `gap=True`，即使序号连续。新进程和重同步后的首个快照记为基线。日志序号按进程去重。
- `runtime_disconnected(reason, awaiting_receipt)` 记录已认证且已收到基线的 SDK 连接异常。事件 `runtime.disconnected` 的原因来自宿主的传输观测，可为 `peerClosed`（收到连接结束信号）、`ioError`（传输读写失败）、`protocol`（消息不符合协议）或 `idleTimeout`（连接空闲超时）。`awaitingReceipt` 表示断开时有请求尚未收到回执。事件只保存原因类别、回执状态和最后收到的运行时位置。请求本身超时仍由动作结果 `SDK_NO_RECEIPT` 记录。
- `event(kind, data)` 支持 `lifecycle` 和 `debugger.stopped`、`debugger.running`、`debugger.attached`、`debugger.detached`、`debugger.exited`。调试器可传入宿主产生的 `stopId` 和正在执行的 `actionId`。停止原因接受 `pause`、`breakpoint`、`exception`、`signal`、`step`、`entry` 和 `unknown`。
- `freeze(reason)` 保存最近故障前最多 30 秒的证据，失败动作结束时也会冻结。检测到退出时立即用 `APP_EXITED` 冻结。之后若确认崩溃，可用 `APP_CRASHED` 更新原因，原冻结时间保留在 `ts`，确认时间在 `confirmedAt`。已确认崩溃的窗口优先于后续普通失败。
- `query(operation, args)` 读取活动时间线。Worker 停止时调用 `close()`，等待后台写线程完成最后一次检查点写入。

活动历史最多保留 8,192 条或 4 MiB，追加时移除超过五分钟的记录。冻结副本随检查点保留，活动历史滚动时可继续查询。持久化在独立线程完成，常规写入以半秒为一批，冻结请求会唤醒写线程立即提交。跨进程读取只返回上一份完整检查点。若宿主被强制终止，最近尚未提交的证据可能丢失。

## 查询

| 操作 | 参数 | 结果 |
| --- | --- | --- |
| `list` | `after` 排除该游标，`limit` 默认为 100，最多 200 | 返回 `events`、`nextCursor`、`latestCursor` 和 `hasMore`。游标过期时返回 `cursorGap` 和丢失游标范围 `lost`。 |
| `explain` | `actionId` | 返回动作与完成回执、带关联方式的 `evidence`，以及证据缺项 `missing`。超过单次响应限制时设置 `truncated`。 |
| `incident` | 可按 `after` 和 `limit` 分页 | 返回冻结原因、时间、范围和证据。容量触及窗口时设置 `gap` 并给出 `lostThroughCursor`。 |

`gap` 表示查询涉及历史缺口，例如 SDK 序号跳跃、重连接、日志丢失或游标过期。分页响应受条数和大小限制。持久化状态可能为 `ready`、`pending`、`missing` 或 `unavailable`。

状态增量的每个字段含 `before` 或 `after`。省略 `before` 表示字段首次出现，省略 `after` 表示字段消失，`null` 表示 SDK 未报告有效值。登录只记录阶段，存储只记录注册字段中的布尔值和整数，网络只记录已注册端点的命中、结果类别、耗时和重试等计数。检查点不会保存账号别名、日志自由文本、动作参数正文、请求体和媒体内容。

关联方式 `inferred` 表示宿主看到同进程的证据发生在动作期间或结束后两秒内。动作没有回执时，时间窗口从动作开始算两秒。下一次动作开始即结束上一次的时间推测窗口，已明确属于另一动作的事件不再推测归因。`explicit` 表示调试器提供了 `actionId`，或 SDK 的顶层 `traceId` 与宿主动作匹配。时间线将它显示为 `trace-<actionId>`。异步回调见 [SDK 追踪](runtime-traces.md)。

内存中的 `storage` 状态变化只能证明 SDK 观测到的值。已注册日志 `storage.save.succeeded` 和 `storage.save.failed` 可提供应用报告的写入结果。`storage.readback` 可提供应用报告的冷启动读回证据。应用没有提供这些事件时，对应证据显示为缺失。

## Studio 查看现场

选择画布上的 iOS 会话，打开「时间线」，可以在「现场」「故障窗口」和「会话日志」之间切换。现场默认显示最近一页，动作名称可以打开关联说明。已停止的会话仍可打开。Android 时间线要求选中本项目租约内的 SDK 应用。切换设备、应用或进程后，Studio 会丢弃前一个选择的在途请求结果。

iOS 检查器的「调试现场」展示当前暂停原因、线程、构建记录和调试器使用情况。暂停时可以读取最多八层调用栈。进程恢复、退出或更换 `stopId` 后，旧栈帧会清除。应用崩溃确认与调试暂停分别显示。
