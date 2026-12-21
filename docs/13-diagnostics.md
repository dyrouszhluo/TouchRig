# 从症状到可复查的故障

这一轮在 Mac 上用扫码登录和独立的 UIKit 装包清单应用「拾径」做对照。保持业务预期不变，先运行含缺陷的版本，再修复应用并用新的请求 ID 关联原运行。以下是 0.4.0-rc.2 在本机的观察结果。跨设备、长时间录制和生产分发仍需单独验收。

## 先读失败原因

| 现象 | 受控复测 | Agent 下一步 |
| --- | --- | --- |
| 扫码后没有重试按钮 | 在 HTTP 500 分支触发 Swift 崩溃，第 4 步报告 APP_CRASHED，SIGTRAP，ContentView.swift 第 46 行。恢复代码后 7/7 | 先读 failure.crash 的 signal 和 frames。只有匹配的符号才输出源码行 |
| 同一个按钮缺失，App 仍在加载 | 缺陷变体返回 ASSERTION_FAILED，实际 5/7。修复后 7/7 | 检查请求、加载状态和重试按钮，按业务故障排查 |
| 装包时退出 | 第 10 步定位到 PackingPlan.swift 第 83 行。修复后 18/18。对正常版本单独执行终止操作只报告 APP_EXITED | 普通退出与未取得足够诊断证据的退出都可能返回 APP_EXITED。保留这一不确定性 |
| 能找到按钮，用户却点不到 | UIKit 中心命中检查返回 intercepted，XCUITest 返回 not_hittable。移除遮挡后两条路径各 13/13 | 显式检查可点击性，再实际点击并验证结果 |
| 标题存在但末尾被截断 | 单行标签需要 225.7 pt，原布局提供 164 pt，修复后 356 pt。场景通过 6/6 | 按标准单行 UILabel 的真实字体和边界测量。遇到自适应缩放等结果不确定的情况转人工或视觉检查 |

扫码和冒烟场景在等待 UI、网络或输入时检查启动得到的进程。进程消失后，系统可能仍在写入诊断。AppLoop 等待匹配的本机 .ips，通常最多 20 秒，符号工具另有 3 秒预算。匹配要求包含本次模拟器、应用、进程、启动和事发时间及已知崩溃信号。Debug 模拟器构建临时启用 dSYM。符号化前核对故障映像的 UUID 和 CPU 架构。如果启动时系统报告完全缺失 bundleInfo，还必须用本次构建的 dSYM 成功定位应用源码行。标识冲突、字段损坏或证据不足时仍返回 APP_EXITED。清理前提取有限的文件名和行号，不复制原始诊断、寄存器和路径。发生崩溃时首个应用栈帧有助于定位，根因仍需结合代码判断。

运行场景时检查 `failure`、`assertions` 和 `cleanup`。扫码和冒烟场景的时间线使用 `failureCode` 记录故障类别，登录验证码仍会被隐藏。会话中查看 `session.error` 和 `session.cleanup`。Studio 在等待时显示正在核对报告，确认崩溃后展示信号和可用的源码行。故障分类使用退出码 4，业务断言失败使用 1。判断成功还需确认清理完成。

## 区分编译错误与运行时崩溃

从 0.4.0-rc.5 开始，iOS 冒烟场景遇到 Xcode 编译失败时，`failure.code` 为 `build_failed`，协议退出码为 4。`processExitCode` 保留编译进程实际返回的值（例如 65），`buildLocations` 只列可确认属于工程的文件名和行号。没有可信位置时该列表为空。

遇到 Swift `fatalError` 时，系统最顶层栈帧可能属于运行库。符号化保留故障线程的首帧地址，对后续调用者按 CPU 架构回到调用指令内，再用 UUID 匹配的 dSYM 查行号。这样可以保留原来落在编译器生成代码里的业务调用位置。在现场只看到按钮回调时，请同时查看 `failure.crash.frames`，并按相同步骤复现。

## 可复跑的检查

在仓库根目录执行，要求完整 Xcode 和可用的 iOS 模拟器。第一条在临时工程中加入和移除一次真实的测试崩溃。需要 macOS 为模拟器进程写入可读的诊断，系统可能提示应用意外退出。其他命令只用合成输入。

~~~sh
python3 -B integration/p1/verify_crash.py --export "$(mktemp -d)/diagnostics"
python3 -B integration/p2/live_receipts.py
python3 -B integration/p2/check_sessions.py
python3 -B -m unittest tests.test_app_exit tests.test_device_lock tests.test_release_scan
~~~

验证修改后的扫码工程时，应把 `app.path` 指向工程相对路径。`@sample` 选择工具内置样例。检查 `inputs.sample` 应为 false，同时比较两次源码摘要。测试脚本还验证用新请求关联旧运行和实际编译的源码已改变。

### 在现有会话定位布局问题

在 Studio 的「点按目标与 UI 检查」读出可见标识，再选择检查类型。在终端替换项目目录、会话 ID 和以下示例标识。

~~~sh
bin/apploop --project "$PROJECT" --json session snapshot "$SESSION_ID"
bin/apploop --project "$PROJECT" --json session snapshot "$SESSION_ID" --check hittable --target addFavorite
bin/apploop --project "$PROJECT" --json session snapshot "$SESSION_ID" --check notTruncated --target title-coast
~~~

`apploop_session_snapshot` 接收同样的 `check` 和 `target`。命令成功只说明拿到了回执。`receipt.check.status` 分为 `passed`、`failed`、`indeterminate`，后两种均不应计作通过。将回归步骤固化为[冒烟场景](ios-smoke.md)。遮挡检查只针对指定点，宽度检查不覆盖全部 SwiftUI、自定义排版或所有本地化组合。

## 输入、调度与交付

- **音频**　过去只看到总数差异。新计数在一次 4 秒实采中定位到模拟器队列溢出，主机送入 207 包，应用收到 195 包。接收队列仍限制为 50 包和 32,000 字节。每次积压最多等待 150 毫秒，释放锁让消费者取包，回落到半容量后重置等待预算。持续超载仍会丢弃旧包并记录原因。复测收到音频 205/205、视频 25/25。只保留格式和计数。物理采集需另行授权，见[复验步骤](verification.md)。
- **笔迹**　写入 PencilKit 后下一帧可能仍是旧图。Input Lab 首次预览等待应用确认笔画数，最多 450 毫秒。Studio 在落笔、撤销和清空后要求刷新。三次合成测试首帧均出现笔迹，撤销或清空后消失。未验证实体 Pencil 和系统触摸事件。
- **并发**　曾发生模拟器锁等待超过 300 秒。共享状态目录的调用按登记顺序竞争，取消、超时和进程被杀后回收排队记录。等待上限保持 300 秒，长时间的占用仍可触发超时。
- **发布扫描**　旧规则将 AppLoopPencilPad 误判为 AppLoopPencil。新规则检查完整桥接名称、已知符号及调试开关。三款应用、两类 SDK 的 6 份未签名 Release 产物均通过，再加入调试标记时均被拒绝。静态检查不证明签名有效，也不代表已上传商店。
