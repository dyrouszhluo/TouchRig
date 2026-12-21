---
name: apploop
description: Build and test iOS and Android apps on a Mac through TouchRig (AppLoop). Use for simulator or device debugging, runtime state and mocks, camera, audio, PencilKit, Studio, mobile CI, and approved release checks. 用 AppLoop 验证移动应用并向编码 Agent 提供可复查的运行证据。
---

# TouchRig

TouchRig 沿用 `apploop` 作为命令和技能名称。

用当前编码 Agent 修复业务代码。用 AppLoop 的 CLI 或 stdio MCP 验证同一问题。将 `APPLOOP` 指向本技能目录的 `scripts/apploop` 绝对路径，`PROJECT` 指向获授权的项目根目录。使用 MCP 时先调用 `apploop_describe`。切换入口前核对 `engineId`、`projectId` 和协议版本。

## 选择入口

| 要验证的内容 | 起点 |
| --- | --- |
| 空项目、安装与同一次运行的报告 | 选择 `core`，运行 `scenario run offline-check`。使用 127.0.0.1 回环 HTTP，不验证 App 构建和设备 |
| iOS 构建、启动、控件或扫码回归 | `doctor`、`scenario list`，按[场景配置](references/scenarios.md)选择项目场景或 `ios-smoke` |
| 已运行的 iPhone 或 iPad、无限画布 | `session list`、`canvas`，见[会话与画布](references/studio.md) |
| 鼠标操作虚拟 Pencil | `canvas --pencil`，见[鼠标书写与应用回读](references/studio.md#apple-pencil-与-pencilkit) |
| 相机、麦克风、录音与 PencilKit | 先用合成源，核对 App 收到的数据和响应，见[输入探针](references/input-probes.md) |
| 登录、日志、网络 Mock、相册、虚拟蓝牙 | 读取[运行时与跨端场景](references/runtime.md) |
| Android 构建或操作、iOS 真机 | 读取[设备与项目](references/devices.md) |
| MCP、CI、Mac Runner、签名与分发 | 读取[调用与交付](references/cli-ci-mcp.md) |

## 复现与复验

根据任务将 `PROFILE` 设为 `core`、`ios`、`android`、`runner`、`delivery` 或 `all`。命令行参数可查 `--help`。执行 Xcode build phases、Gradle 脚本和 App 代码前确认项目可信。仅在用户需要示例时选择内置演示，单独标注样例结果。

```sh
"$APPLOOP" --project "$PROJECT" describe --profile "$PROFILE" --json
"$APPLOOP" --project "$PROJECT" scenario list --json
REQUEST_ID="$(uuidgen)"
"$APPLOOP" --project "$PROJECT" scenario run "$SCENARIO" --request-id "$REQUEST_ID" --json
```

记录失败步骤、断言、运行 ID、目标和测试层次。同一次提交重试时保持参数和请求 ID 一致。修改业务代码后使用新请求 ID 和相同断言复验，场景可传 `--parent-run "$FAILED_RUN_ID"`。异步受理后继续查询终态。报告前后差异、产物、清理结果和未覆盖行为。

进程退出后读取 `failure.code` 或 `session.error.code`。`APP_CRASHED` 有匹配的本地崩溃记录，先读 `crash.signal` 与 `crash.frames`。`APP_EXITED` 仅确认进程消失。UI 超时、业务断言失败与崩溃要分别报告。排查遮挡和截断时用 `hittable`、`notTruncated`，并核对执行动作后的业务状态。

## 操作边界

- Mac 摄像头、麦克风、现有设备、屏幕内容、私网配对和应用分发分别按用户授权操作。无需视觉证据时读取结构化状态，避免把画面、原始媒体、令牌或配对链接写入报告。
- 为自己创建的会话、设备租约和任务保留 ID。即使失败也定向清理并确认结果。接管用户已有会话时遵循用户指定的生命周期。
- 说明证据来自模拟器、真机、应用回调还是文档。PencilKit 读回仅证明文档变化。硬件、签名身份或服务缺失时报告具体限制。
