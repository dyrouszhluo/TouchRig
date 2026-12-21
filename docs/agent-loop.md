# TouchRig 3.3 · 从画面到复验

产品和测试在 Studio 中指出一个问题，已有的编码 Agent 在同一台 Mac 上接手。提出人最后核对原卡和新画面。项目继续使用 `apploop` 作为命令和 Skill 名。

![西高地课堂的成长记录被框选，并填写冷启动后的预期](images/review-studio.png)

## 整体架构

```mermaid
flowchart TB
  P[产品 · 测试 · 开发] <-->|操作、检查、圈选和复验| Canvas[Studio 无限画布]
  A[已有的编码 Agent] <-->|按需使用 Skill| Host[CLI · MCP · 本地 CI]
  Canvas <--> Card[项目走查卡 · 原图、预期和历次证据]
  Host <--> Card
  Card <--> Devices[设备管理 · 目标 App 和租约]
  Devices --> I[iPhone / iPad 模拟器]
  Devices --> D[Android 模拟器]
  Host --> Runtime[RuntimeKit · 业务状态]
  Host --> Debug[时间线与故障诊断]
  Runtime <-->|仅对已接入的 Debug 应用| Devices
  Debug <--> Devices
```

Studio 和 Agent 共用同一项目目录和同一个本机状态目录。提交会生成一个可复制的 `touchrig://review/…` 引用。支持资源的 MCP 宿主能直接读取这张卡，其他宿主可以用 `review show`。已有 Agent 等待走查时可调用 `review wait`。它不会自行向聊天软件、云模型或远程 CI 发送报告。

## 哪些模块配合

| 模块 | 可以回答的问题 | 入口 |
| --- | --- | --- |
| 设备与画布 | 操作的是哪一台设备、哪个应用、哪个控件 | [冻结与圈选](walkthrough.md) |
| RuntimeKit | 页面变了吗，测试账号一致吗，登记的状态是新的吗 | [状态流](runtime-stream.md) · [埋点](runtime-traces.md) |
| Timeline 与调试器 | 第一次偏差出现在哪，进程是暂停、卡住还是崩溃 | [时间线](timeline.md) · [iOS LLDB](debugger.md) · [Android 故障](android-diagnostics.md) |
| 测试与交接 | 修改后是否在新进程重跑了原用例，证据属于哪个版本 | [原断言](agent-handoff.md) · [走查卡 Skill](../skills/apploop/references/reviews.md) |

## 一张卡怎样完成

```mermaid
sequenceDiagram
  participant P as 提出人
  participant S as Studio
  participant A as 编码 Agent
  participant D as 设备与调试工具
  P->>S: 冻结画面、标出问题、填写预期
  S->>A: 加入项目上下文，等待认领
  A->>D: 读取现场、定位并绑定原始失败
  D-->>A: 返回状态、步骤或异常栈
  A->>D: 修改代码，在新构建重跑
  D-->>S: 回填原卡，保留前后画面和历次结果
  alt 条件不同或证据不完整
    S-->>A: 待补证，说明原因
  else 证据满足复验条件
    S-->>P: 待复验
    P->>S: 确认，或重开原卡
  end
```

## 真实模拟器验收案例

### iOS · 课程完成后重启

![前后同一处放大，学习记录从 0 / 6 恢复为 1 / 6](images/review-westie.png)

测试工程刻意让进度保存失效。第 14 步重启进程，保留应用数据容器。第 17 步读取成长记录，预期的已学标识缺失。新的 Agent 只拿到项目和便携 Skill，认领原卡，修复本地持久化。原用例 18 项检查通过，照护打卡的 16 项检查也通过。重开后重交上次的通过报告，系统返回 `STALE_RUN`。重新构建和复测才回到待复验。

### Android · 让登录按钮说明用途

![Android Lab 两次安装的原始按钮，从 Sign in 变为 Sign in to the demo](images/review-android.png)

两个 Debug APK 先后安装到 Android 15 模拟器。第一次复验故意换成已登录状态，系统返回 `ACCOUNT_MISMATCH`。新进程重新回到未登录首页后，选区可以对比。有没有解决文案问题由提出人判断。

## 适用范围

- iOS 项目场景使用原始失败、相同断言与新进程的关联运行。场景允许保存截图时可直接使用匹配的终帧。缺少时另行提供已授权的冻结帧。纯界面走查要求状态、页面和记录到的操作序列可比。场景通道仅支持项目 iOS 用例，Android 使用画面复验。
- 运行时只采集在 Debug SDK 中登记的数据。账号通过本项目的本地摘要比较。Android 调试器检测是采样结果，不能排除采样间隙或接入前的干预。系统只对已采到的证据作判断。旧 SDK、无证据和缺失的时间线可能需要重新采集。
- 走查卡以本机操作系统用户、项目和私有状态目录为边界。Studio 的确认入口面向本机提出人，CLI 与 MCP 无确认工具。多人共用同一系统账号时无法区分具体个人。请在各自受信工作区操作。
- 上述结果覆盖 iOS 与 Android 模拟器。实体设备、生产服务、商店审核和实际发布不在这次验收内。已有发布功能仍按单独的批准流程运作。
