# Android 异常诊断

`apploop_android_diagnostics` 和 `android diagnostics` 读取 Android 已经写入 logcat
的 Java/Kotlin 未捕获异常、原生崩溃和 ANR 证据。应用退出后仍可查询保留在缓冲区里的记录。
普通应用日志和已经捕获的异常不在查询范围内。

调用时传 `serial` 和 `package`，自有模拟器传 `leaseId`，对一个已获授权的现有设备
显式传 `allowDevice: true`。目标包须在 Android 当前用户内安装并拥有独立应用 UID。
独立进程通常以 `package:进程后缀` 命名，可按 PID 过滤。同名进程必须有 UID/PID 证据才能归属到目标应用。共享 UID、工作资料用户和隔离 UID
的进程不在覆盖范围内。

在复现前调用一次，添加 `checkpoint: true`，记下返回的 `checkpointId`。复现后用同一个
项目、设备、包和租约再次调用，传 `checkpointId`。检查点在 Mac 的项目私有目录保留
15 分钟，最多保留最近 128 个。比较基于同一设备的日志时间戳，严格排除与检查点时间相同
或更早的故障。检测到设备重启或设备时间明显变化时，工具要求重新取检查点。
省略 `checkpointId` 时查询最近 120 秒。收集时可传 `pid` 和 `limit`，默认返回最新
10 条故障，最大 20 条。

```sh
bin/apploop --project "$PROJECT" --json android diagnostics \
  --serial "$SERIAL" --lease-id "$LEASE_ID" --package "$PACKAGE" --checkpoint

bin/apploop --project "$PROJECT" --json android diagnostics \
  --serial "$SERIAL" --lease-id "$LEASE_ID" --package "$PACKAGE" \
  --checkpoint-id "$CHECKPOINT_ID"
```

| 字段 | 含义 |
| --- | --- |
| `evidenceStatus` | `found` 有适用范围内的证据，`notObserved` 表示可读记录内未观察到，`unknown` 表示缓冲区不可读或采集发生截断 |
| `events[].kind` | `javaCrash`、`nativeCrash` 或 `anr` |
| `events[].sources` | 选中应用 UID 的 `AndroidRuntime`、`libc`，有包名和 UID 证明的 `DEBUG`，或系统 UID 写入的 `am_crash`、`am_anr` |
| `events[].processStatus` | `exited` 有匹配的 Activity Manager 退出记录，`unknown` 表示缺少与该次故障对应的退出证据 |
| `missing` 和 `events[].missing` | 分别列出缺失的来源和该故障无法核实的字段 |
| `buffers` 和 `truncated` | 缓冲区读失败、触发输入上限后的尾部采样，以及事件数量限制可见 |

异常类型只返回许可列表中的标准类，原生信号只返回经编号校验的标准信号。其他详情只保留
已观察的栈帧数量、已分类的 ANR 原因，以及足以定位目标进程的元数据。异常消息、线程名、
用户内容、原生地址、路径、符号、原始栈、其他应用名称和原始日志不会写入状态或返回给调用方。
工具读取固定缓冲区，既不清空日志也不调整日志配置。

覆盖范围取决于设备对 Android 二进制 logcat、UID 过滤和设备时间命令的支持。
环形缓冲区可能已覆写故障记录或用于关联 UID 的进程启动记录，空结果只能描述可核实的保留窗口。ANR 证据表明系统报告过无响应，
主线程调用栈仍需在复现期间另行捕获。需要真实模拟器自检时，可使用独立的
[Debug 验收样例](../integration/android-diagnostics/README.md)。

实现参考 [Android 日志工具](https://developer.android.com/tools/logcat)、
[AOSP 日志记录头](https://android.googlesource.com/platform/system/logging/+/refs/heads/main/liblog/include/log/log_read.h)
及 [Activity Manager 事件格式](https://android.googlesource.com/platform/frameworks/base/+/refs/heads/main/services/core/java/com/android/server/am/EventLogTags.logtags)。
