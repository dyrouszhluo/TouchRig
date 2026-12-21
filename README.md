# TouchRig

**TouchRig** 是运行在 macOS 上的 iOS 与 Android 开发和测试工具。项目原名 AppLoop，继续使用 `apploop` 命令、Skill 名、MCP 接口和项目配置，已有脚本可直接使用。

让已有的编码 Agent 构建移动应用、操作设备、复现故障并核对修复。**Skill 提供操作流程，CLI、stdio MCP 和本地 CI 共用一套实现。** 可以直接在终端使用，也可以让 Codex、Claude Code 或其他宿主接手同一项目的运行记录。运行 TouchRig 无需模型密钥。

![AppLoop Studio 同时显示 Android Lab 的登录状态和 iPad Input Lab 的 PencilKit 画布](docs/images/studio-mobile.png)

图中左侧是开启自动刷新的 Android 35 模拟器，右侧是 iPad 模拟器的实时 App 窗口。笔迹由合成输入写入 PencilKit。两台设备均运行随包样例。[双端画布验收脚本](integration/studio/mobile.md)

## 3.2.0-rc.1 · 在画布上直接指出问题

在 iOS 或 Android 模拟器画面上操作 App，切到「检查」看坐标与层级，或用矩形和套索圈出问题。填写预期并提交后，任意 Agent 在同一项目调用 `project state` 就能找到卡片，按需读取标记图、当时的业务状态和操作历史。

[在自己的 App 上试一次](docs/walkthrough.md) · [让 Agent 接手走查卡](skills/apploop/references/reviews.md)

## 3.1.0-rc.1 · 从一次操作查到失败位置

```mermaid
flowchart LR
    A[点一次操作] --> B[回看数据和网络变化]
    B --> C{应用有响应吗}
    C -->|调试暂停| D[查看线程、栈与变量]
    C -->|进程退出| E[核对崩溃记录]
    C -->|主线程无响应| F[检查阻塞位置]
    D --> G[在新进程重跑原断言]
    E --> G
    F --> G
```

[时间线](docs/timeline.md) 将操作与 [SDK 记录](docs/runtime-traces.md) 放在一起，区分明确关联和时间推测。用 [iOS 模拟器 LLDB](docs/debugger.md) 检查断点、单步和异常，或在 [Android 诊断](docs/android-diagnostics.md) 中检查 Java 异常、原生信号和 ANR。版本分支为 `release/3.1`。

## 3.0.0-rc.1 · 让 Agent 看见 App 的状态变化

在 `release/3.0` 中，iOS 模拟器和 Android 调试包可以主动推送登录态、页面、业务计数、日志和 Mock 命中。画布区分设备在线、应用已连接和数据过期。旧版 Debug SDK 可继续手动读取。

```mermaid
flowchart LR
    A[先读状态] --> B[点击或执行已注册动作]
    B --> C[等待业务条件成立]
    C --> D[核对页面与数据]
    C -->|断线或数据缺失| E[重新读取并说明缺口]
```

从运行中的会话开始，使用 [实时调试指南](docs/runtime-stream.md) 接入应用，或直接运行下方双端演示。上一版代码保存在 `release/2.0`。

## 先跑一次

从本仓库根目录执行。源码和便携包均以 macOS 为目标，控制层使用 Python 3.9+ 标准库。iOS 需要 Apple Silicon Mac、完整 Xcode 与可用的 iOS Simulator runtime。仅运行 Android 时准备 [Android SDK 与 AVD](docs/android.md)、JDK 17 和 [Gradle](docs/gradle.md)。

```sh
bin/apploop --version
bin/apploop scenario run offline-check --json
bin/apploop devices list --json
bin/apploop canvas
```

`offline-check` 只检查任务调度和报告流程。打开 Studio 后可启动内置 iPhone 或 iPad 演示，也可添加已经存在的设备和 Android 虚拟设备。相机和麦克风默认关闭。退出前停止自己创建的会话，核对清理结果。

**用鼠标试写虚拟 Pencil**。双击便携包里的 `AppLoop Pencil.command`，或运行 `bin/apploop canvas --pencil`。按住鼠标左键拖动，滚轮调压力，右侧调仰角和方位角。点击 **启动 iPad 模拟器** 后，新笔划在抬笔时写入应用里的 PencilKit 画布。已有 Studio 窗口按 `Shift + P` 即可打开。[鼠标操作与应用回读](docs/09-p2.md#用鼠标操作虚拟-pencil)

**直接体验图中的双端演示**。有 iPad 模拟器、测试用 AVD 和离线 Gradle 依赖时，双击便携包中的 `AppLoop Mobile Lab.command`，或使用下面的命令。将默认的 `AppLoop_API_35` 换成本机的测试配置名。

```sh
bin/apploop canvas --mobile-demo AppLoop_API_35
```

两端从临时项目启动。选右上角**双端回归 → 运行回归**，查看登录和异常恢复的逐端断言、重置状态，下载 JSON。需要观察 Android 登录画面的变化时，在检查器手动开启自动刷新。选**结束演示**后在启动窗口核对回收结果，演示限时 15 分钟。[操作与清理说明](docs/09-p2.md#跨平台画布)

在真实项目里，先把 `PROJECT` 换成项目根目录。只运行与目标平台相符的命令。

```sh
PROJECT="/absolute/path/to/project"
bin/apploop --project "$PROJECT" scenario list --json
bin/apploop --project "$PROJECT" scenario run ios-smoke --json
bin/apploop --project "$PROJECT" android doctor --path .
bin/apploop --project "$PROJECT" android build --path .
```

iOS 仅有一个可发现的工程与 scheme 时可直接运行 `ios-smoke`。需要指定 scheme、操作控件或验证状态时，参考 [iOS 工程接入](docs/07-usage.md)。Android 的 `--path` 是项目内相对目录。构建会执行项目脚本，应用可以访问它配置的服务，请只对可信源码运行。

## 接入已有 Agent

从解压包操作时，将 `bin/apploop` 替换为解压后的 `apploop/scripts/apploop` 绝对路径，保留整个 `apploop` 文件夹。双击其中的 `AppLoop Studio.command` 可以独立打开演示工作区。

```sh
# 先预览，确认后安装到宿主技能目录
bin/apploop setup --target codex
bin/apploop setup --target codex --apply

# 其他支持 Skill 的宿主可选择 claude 或明确指定技能父目录
bin/apploop setup --target directory --destination "$HOME/my-agent/skills" --apply

# 打印项目级 stdio MCP 配置，或直接在宿主启动服务
bin/apploop --project "$PROJECT" setup --target mcp --profile ios
bin/apploop --project "$PROJECT" mcp serve --profile ios
```

支持 `core`、`ios`、`android`、`runner`、`delivery` 与 `all`。默认 `all`。按任务选择较小的工具集，减少每次向模型提供的工具描述。用 `describe --profile android --json` 查询实时目录和参数。MCP 配置在返回值的 `mcpConfig` 字段中，按宿主格式使用。跨入口复用运行记录前核对 `engineId` 与 `projectId`。[安装、升级与卸载](docs/setup.md) · [分组与调用](docs/mcp-profiles.md) · [Skill 入口](skills/apploop/SKILL.md)

可以这样交给编码 Agent。

> 用 $apploop 复现登录接口返回 500 后一直加载的问题。检查 App 的实际页面、登录态和 Mock 命中次数，修复后重跑原来的断言，给出前后报告。只使用合成输入。

## 在两端重放同一场景

仓库内的 Input Lab 和 Android Lab 注册了同一套业务观察点。内置 `runtime-login` 有 9 个步骤、每端 35 项断言，覆盖登录、路由、网络 Mock、未命中、切换账号和退出。Android 还会按资源 ID 点击登录并核对界面。加上 `--include-recovery` 会复用同一对设备，额外验证 HTTP 500、超时、登录失效、重新登录和账号隔离，每端再执行 11 步、45 项断言。

```sh
bin/apploop android avds
ci/check-mobile.sh --project "$PWD" --avd YOUR_AVD --include-recovery --output-dir ci-out/mobile
```

用本机已有 AVD 名替换 `YOUR_AVD`。依赖已缓存时可加 `--offline`。脚本启动临时目标、执行检查并回收，输出 `mobile.json` 与 `mobile.junit.xml`。可传 `--ios-only` 并省略 Android 参数，或加 `--android-only`。项目自己的场景放在 `apploop/journeys/`，可对已选目标调用 `journey run`。[双端 CI](docs/mobile-ci.md) · [自定义跨端场景](docs/journey.md) · [扫码和输入回归](ci/README.md)

## 接手已有的 UI 故障

在原项目和同一个 `APPLOOP_HOME` 中先查未完成的工作。用 `open` 中的失败 ID 阅读报告，按原场景修复应用后再严格复验。

```sh
bin/apploop --project "$PROJECT" --json project state --profile core
bin/apploop --project "$PROJECT" --json run report "$FAILED_RUN_ID"
bin/apploop --project "$PROJECT" --json scenario run "$SCENARIO" \
  --fresh --request-id "$(uuidgen)" --parent-run "$FAILED_RUN_ID" --require-fix
```

普通场景通过只回答本次测试的结果。对于 iOS 模拟器 UI 断言失败，严格复验还核对原验收条件、实际驱动、运行环境、源码和产物。改弱测试、复用旧请求、缺失证据均无法关闭原问题。跨工作树可显式交接历史故障信息。[交接规则和 CI 退出码](docs/agent-handoff.md) · [发布验证器策略迁移](docs/store-adapters.md#verifier-policy)

## 按能力接入

| 需求 | 入口与能力边界 |
| --- | --- |
| 相机、麦克风、录音与 UI | [会话和无限画布](docs/09-p2.md) · [CaptureKit](providers/capture-kit/README.md) · [编译条件诊断](docs/conditions.md)。适配发生在目标 Debug 模拟器进程中，需应用包含对应采集路径。 |
| 实时状态、脱敏日志与网络 Mock | [操作和等待条件](docs/runtime-stream.md) · [Swift RuntimeKit](providers/runtime-kit/README.md) · [Kotlin RuntimeKit](providers/android-runtime/README.md)。只公开应用主动注册的字段、动作和测试端点。 |
| 手写、图库与外设 | [原生 iPad 伴侣](docs/native-pencil.md) · [应用内虚拟 GATT](providers/gatt/README.md) · [相册导入](skills/apploop/references/runtime.md)。PencilKit 文档回执不代表 UIKit 收到真实硬件触摸。 |
| 真机与模拟器 | [Android ADB 和 AVD](docs/android.md) · [iOS 设备管理](docs/physical.md) · [iOS 真机测试计划](docs/physical-tests.md)。现有设备须显式选定并授权。 |
| 团队执行 | [资源池和租约](docs/pool.md) · [Mac Runner](docs/mac-runner.md)。注册主机和已评审提交，任务可以查询、取消并核对回收。 |
| 发布 | [构建、签名和分阶段审批](docs/delivery.md) · [TestFlight 与 App Store](docs/store-adapters.md) · [Google Play](docs/google-play.md)。需管理员独立部署。签名、上传、测试分发与上线各自授权，MCP 不提供审批工具。 |

## 验收与开发

[故障诊断与复测](docs/13-diagnostics.md) · [上一版验收记录](docs/12-acceptance.md) · [分模块任务表](docs/11-roadmap.md) · [P2 硬件实测记录](docs/10-p2-acceptance.md) · [架构设计](docs/01-architecture.md)

```sh
tools/check-host.sh
python3 tools/package_skill.py /absolute/new/path/apploop
```

主机测试需要 Xcode、Swift、Node.js、Ruby 与 Git，使用本机测试替身和合成媒体。可选设备、浏览器、签名和平台服务的测试条件见[验证手册](docs/verification.md)。源码内含演示数据。仅在用户允许时采集设备或读取画面。分享证据前清除私人内容、路径、配对链接和凭据。

[MIT 许可证](LICENSE) · Copyright (c) 2026 AppLoop contributors。分发时保留版权和许可声明。Xcode、Android SDK、系统镜像、JDK、Gradle 和商店账号不随包分发。

### 0.4.0-rc.7 的交付变化

在生产 beta 后用[内测实装和资料校验](docs/publish-proof.md)生成公开审批摘要。提交超时先[对账](docs/reconciliation.md)，不要重建计划重复投递。取得提交回执后，用[上线观察](docs/observation.md)分别查询审核、可下载性、实装和健康。生产部署需要独立的验证和观测程序，离线样例仅用于验证流程。

### 0.4.0-rc.6 的验收变化

[iOS 场景](docs/ios-smoke.md)支持 XCUITest 文本输入、滑动，以及应用内的冷启动和测试端点断开与恢复。重启前后检查同一数据容器，并在新进程中重新验证界面。

生产签名前，`ci/check-candidate.sh PROJECT PRODUCTION_PROFILE` 从指定提交验证场景、关键业务流程、真机和 Release 启动。可额外要求注册式 Mac Runner 复验。旧生产配置需要先按[验证器安装及迁移](docs/store-adapters.md)固定策略摘要与验证程序，再创建新计划。iOS Release 模拟器启动验证器随源码提供，业务流程和真机程序由项目管理员配置。CI 不执行签名或分发。
