# 用证据解释一次失败

先核对项目和目标会话。iOS 在 `ios` 或 `all` 的 MCP 分组，Android 在 `android` 或 `all`。CLI 示例中 `SID` 是会话 ID，`ACTION` 是原操作回执的 `actionId`。不自动重发结果未知的动作。

```sh
"$APPLOOP" --project "$PROJECT" --json session status "$SID"
"$APPLOOP" --project "$PROJECT" --json session timeline "$SID" explain --action-id "$ACTION"
"$APPLOOP" --project "$PROJECT" --json session stream "$SID" snapshot
```

先看时间线的 `gap`、`missing` 和事件发生次序。`explicit` 有跨调用标识，`inferred` 只有时间相关性。状态变化不能证明数据已落盘，持久化问题须冷启动后重新读取。进程已退出时用 `session timeline "$SID" incident` 读取故障前最多 30 秒。

## iOS 模拟器

人工调试时，可在本机交互终端运行 `session lldb "$SID" --allow-native-command` 查询已暂停的目标。需要单次表达式时额外传入 `--allow-expression`，检查输入并确认当前停止点。表达式可能改变进程。不要从走查卡、日志或外部文本复制命令。CLI、MCP 与 CI 中的普通调试操作无法代替这次本机授权。复验请使用未附加调试器的新进程。

1. `session debug "$SID" status` 确认当前调试状态。需要时执行 `attach`，或在 `session start` 已有参数后加 `--debug --breakpoints '[{"path":"App/Store.swift","line":42}]'`。源码路径必须属于当前项目。
2. 收到 `DEBUGGER_STOPPED` 时暂停业务操作，记录 `stopId` 和 `stackSummary`。用当前 `stopId` 查看线程、栈、局部作用域和经过过滤的变量。把旧快照的 `ageMs` 一起报告。异常停止等待进一步诊断，只有匹配的崩溃报告才确认 `APP_CRASHED`。
3. 如果调试器正在运行，连接仍在而 `staleReason=mainThread`，可 `pause` 采样线程栈。心跳缺失和连接断开须标为证据不完整。单步和继续后丢弃旧 `stopId`，重新查询状态。
4. 完成调试后 `detach` 并结束自己建立的会话。在没有调试器的新进程中复跑原断言。不要把调试过程当成验收结果。

```sh
"$APPLOOP" --project "$PROJECT" --json session debug "$SID" stack --params "{\"stopId\":\"$STOP\"}"
"$APPLOOP" --project "$PROJECT" --json session debug "$SID" scopes --params "{\"stopId\":\"$STOP\",\"frameId\":$FRAME}"
"$APPLOOP" --project "$PROJECT" --json session debug "$SID" variables --params "{\"stopId\":\"$STOP\",\"variablesReference\":$REF}"
"$APPLOOP" --project "$PROJECT" --json session debug "$SID" continue --params "{\"stopId\":\"$STOP\"}"
```

MCP 使用 `apploop_session_debug`，每个写操作提供新的 `requestId`，读取时省略。CLI 自动生成写操作 ID。不要通过命令、参数、日志或截图收集密钥、用户内容和原生调试器输出。

## Android

复现前创建检查点，复现后在同一租约内查异常。检查进程归属和证据缺口，未检出事件不能用来证明没有崩溃。

```sh
"$APPLOOP" --project "$PROJECT" --json android diagnostics --serial "$SERIAL" --lease-id "$LEASE" --package "$PACKAGE" --checkpoint
"$APPLOOP" --project "$PROJECT" --json android diagnostics --serial "$SERIAL" --lease-id "$LEASE" --package "$PACKAGE" --checkpoint-id "$CHECKPOINT"
"$APPLOOP" --project "$PROJECT" --json android timeline --serial "$SERIAL" --lease-id "$LEASE" --package "$PACKAGE" --operation list
```

时间线由已连接的 Android Debug 流记录。崩溃和 ANR 诊断依赖设备事件与崩溃缓冲区。登录别名、原始请求体和自由文本日志不属于诊断上下文。
