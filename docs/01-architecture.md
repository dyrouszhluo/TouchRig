# 01 · 整体架构

本页描述目标架构。首版本地实现由 Python 控制层、Swift 和 Objective-C 组件组成，运行进程与存储方式见 [首版验收](08-acceptance.md)。

具体的包边界、替身与联调要求见 [独立开发任务](05-workstreams.md)。以下组件描述运行时协作关系，不规定开发先后。

## 当前实现

从[项目入口](../README.md)按需选择 Skill、CLI、MCP 或 CI。当前控制层用 Python，提供方独立维护 Swift、Objective-C 和 Kotlin 源码。工具声明、场景、会话、设备与团队交付的依赖和验收分别见[任务表](11-roadmap.md)和[验收记录](12-acceptance.md)。下文保留最初设计和演进方向，实际参数查 `bin/apploop describe --json`。

## 产品边界

用户从任意编码环境发起任务。Agent 在用户的工作树或隔离 worktree 写代码，AppLoop 负责把指定源码变成可操作的应用，并返回能独立复核的测试证据。首期只要求 Mac 上的 Xcode 和 iOS Simulator，不要求桌面 UI、云账号或指定模型。远端 Web IDE 后续通过受控 Mac Runner 提交任务。

```mermaid
flowchart TB
  Agent --> Skill
  Skill --> CLI
  Skill --> MCP
  CI --> CLI
  CLI --> Core
  MCP --> Core
  Canvas --> Core
  Core --> Build
  Core --> Sessions
  Sessions --> Devices
  Sessions --> Scenario
  Devices --> Simulator
  Devices --> HardwareBridge
  HardwareBridge --> Simulator
  Scenario --> UI
  Scenario --> Runtime
  UI --> Evidence
  Runtime --> Evidence
  Build --> Evidence
  HardwareBridge --> Evidence
  Evidence --> Core
```

## 执行拓扑与选型

- **本地模式**。每个 macOS 用户一个按需启动的 Core 服务，CLI、MCP stdio 进程、工作台通过仅当前用户可访问的 Unix socket 提交请求。首次协商协议主版本，冲突时停止并提示升级。CI 在任务临时目录启动独立 Core，任务结束退出。共用执行库和场景解析器。
- **首期建议 Swift Package + 少量 Objective-C**。Mac 服务、CLI、模拟器测试宿主共用 Swift 数据模型，Objective-C 仅用于需要运行时适配的边界。分别编译 macOS 宿主和 iphonesimulator 组件。启动外部工具使用参数数组和受限环境。先以 JSON Schema 固定协议，MCP 可用独立适配器。暂缓引入 Rust、Node 和桌面框架，避免首版维护多套模型。后续 Android 可由 Mac 调用 Gradle、ADB 与 Kotlin 侧组件。
- **项目输入**。拟用 apploop.yaml 描述 workspace/project、scheme、configuration、bundleID、设备模板、测试适配器、场景目录与证据保留策略。自动发现产生候选，多工程歧义时返回候选，不自行改工程。配置只引用资源和凭据别名，禁止任意脚本字段。Xcode 工程本身可执行构建脚本，陌生仓库必须使用隔离 Runner。
- **存储**。会话索引与租约用 SQLite，原始事件追加到 JSONL，媒体及构建产物写独立目录。对外提供相对路径和内容摘要，避免把宿主绝对路径写入可分享报告。

## 责任分配

| 组件 | 输入与输出 | 关键约束 |
|---|---|---|
| Project / Build | Xcode 工程 → 结构化诊断、.app、xcresult、符号表引用 | 记录 commit、未提交差异摘要、依赖锁、SDK、架构、构建参数与增强版本。隔离 DerivedData，缓存命中仍校验产物 |
| Device Manager | 目标模板 + 所需输入语义 → 设备租约、启动计划、增强结果 | 自动准备缺失输入，记录实际送达层。真机和模拟器分别实现 |
| Runtime Inspector | 系统日志、可选 Debug SDK → 登录态、路由、网络、业务快照 | 无 SDK 时标记未知。登录、过期、切换账号由项目注册测试动作，仅允许测试后端 |
| Scenario Engine | 声明式场景 → 有序步骤与断言 | 区分硬件输入、网络桩、业务桩。保存随机种子、时钟、素材摘要、初始数据与清理策略 |
| UI Driver | Accessibility 标识、手势、等待条件 → UI 树与截图 | 首选 XCUITest 测试宿主，评估构建和启动开销。坐标操作记录方向和缩放，视觉判断单独标注 |
| Evidence | 多源事件 → 时间线、失败摘要、JUnit、媒体引用 | 来源、可信范围、丢失事件数必须可查。缺少必需证据不可通过 |
| Delivery | 经验证的源码 → 独立 Release 构建与分发记录 | 重建签名产物，检查调试组件缺失，绑定审批与产物摘要。上传、外测和公开发布分别授权 |

## 一次任务如何流转

1. Agent 明确验收条件，固定项目快照和场景版本。预检 Xcode 路径、Runtime build、可用空间和测试权限。
2. Core 创建 run，编译和申请设备可并行。一个 run 可有多个 session，每个 session 绑定设备、安装产物与输入配置。Agent 修改代码后新建 run 并关联 parentRun。
3. 启动媒体源，准备相册和测试数据，安装应用。按启动计划加载增强组件，等待握手，再由 UI Driver 执行用户行为。XCUITest 不得另行重启成未增强进程。
4. 对照断言收集证据。出现失败时先保存最后一帧、UI 树、脱敏日志和状态，再撤销 Mock、关闭输入和释放设备。Agent 读取失败步骤，修改源码后重跑正常与异常用例。
5. CI 从同一份受版本控制的场景重新执行，比较输入摘要、测试层次和结论。发布只能引用审核过的源码和独立 Release 验证结果。

状态机为 queued → preparing → ready → running → collecting → finished。取消、超时、崩溃均进入 collecting。分别保存 outcome 和 cleanup 状态。租约带心跳与递增代号，旧客户端不能控制重新分配的设备。进程中断后按所有权回收本工具创建的资源，用户已有设备不自动抹除。只读观察者可并存，人工接管时暂停自动操作并记录干预，CI 结果标记不可复现。

## 观测与扩展

事件至少含 runId、sessionId、source、seq、单调时间、stepId、kind、payloadRef。跨进程校时保留偏差范围。请求 ID、业务 trace 与控件 ID 关联行为，只有时间接近时标为候选关联。默认只采集脱敏摘要，原始媒体按项目策略显式保留。测试账号只返回别名。

新项目模板提供登录、日志、网络、路由和状态注册点。已有工程允许只接入平台层，按需引入 SDK。网络超时优先在测试服务或应用网络适配器生成，记录命中次数。未命中时拒绝向生产服务回落。

无限画布按 session 订阅画面、日志、Mock、状态与断言。拖入素材即发同一条 Core 命令。多设备同步按语义标识执行并分别断言。离屏停视频，保留事件。时间轴回放呈现历史证据，重新执行创建新会话。Android 优先复用官方模拟器能力，真机保留独立硬件验证通道。远程 Mac 先提供单任务隔离 Runner，再评估设备池。
