# P2 · 验收记录与模块边界

2026-12-20，Apple Silicon Mac，Xcode 27.3 (27C47)，iOS Simulator 27.3 (24C64)。系统 Python 3.9.6 运行控制层，Python 3.12 的独立客户端使用 MCP SDK 1.30.0。使用说明见 [Studio 与实时输入](09-p2.md)。

**已验证** Mac 实体相机与麦克风向专用模拟器 App 送达数据，两个模拟器各自的实时 App 窗口和输入，PencilKit 文档笔迹与应用通知，以及 Studio 画布和 CLI、MCP 共享会话。**尚未验证** 实体 iPad 与 Apple Pencil 的局域网书写，UIKit 系统级 Pencil 触摸、蓝牙直连、设备录制质量及长期音画同步。

## 实体采集与合成测试分开记录

| 检查 | 接收方与结果 |
|---|---|
| Mac 摄像头与麦克风，授权后同时采集 4 秒 | 两个独立采集会话的应用回调收到 30/30 帧 640 × 480 BGRA 视频和 201/201 包 16 kHz 单声道 PCM16LE 音频，每包 320 个采样点。这轮两路均无丢弃，随后清理完成。 |
| 单个 `AVCaptureSession` 与预览层，合成输入 | 同一会话的两个独立输出连接都收到正确格式，预览区有变化的彩色像素。暂停后回调和画面不再变化。移除视频输出、解绑并重新挂接图层后重启，预览恢复、音频继续、视频数据回调保持不变。`videoLayer` 从数据回调变为预览层。 |
| 编译后的独立扫码工程，合成输入 | MCP 控制 CLI 创建的会话，点击 `scanButton`，读取 `scanningIndicator`。4 秒送出 40 帧，应用确认 35 帧，另 5 帧被丢弃。重复请求未重复开始。缺少物理输入许可时得到 `DEVICE_CONSENT_REQUIRED`。 |
| 双模拟器，合成输入 | iPhone 收到 72/72 帧，iPad 收到 299/299 包，另一种媒体均为 0。预览解码尺寸分别为 392 × 850 和 555 × 850。切换 iPhone 来源并停掉 iPad 后，iPhone 继续收到数据。两台设备均完成清理。 |

早期实测曾在 208 个音频包中丢弃 90 个。将按定时器拉取改为到包触发，在回调完成后继续处理队列，再取得上表的物理输入结果。此后新增的单会话和预览层适配仅用合成信号复测。实体采集验收只保留计数与格式。报告内的界面截图使用模板或合成信号，不含实体摄像头画面。

实时视频在消费者繁忙时保留最新一帧，音频队列有容量限制。自然结束时等候在途回执，仍有缺口则返回 `MEDIA_RECEIPTS_INCOMPLETE`。送达量和丢弃量可独立核对，不能将一次短测外推为无损或恒定帧率的保证。

## 笔迹、画布和生命周期

- 脚本重放一条 33 点曲线，应用读回压力范围 0–1、仰角 0.8–1.3 rad、方位角 0–2 rad。检查悬停、取消、同 ID 重试、撤销、清除和原生按钮点按。iPhone 没有收到发给 iPad 的笔迹。
- 在无头 Chromium 中使用模拟的 `pointerType=pen` 事件访问回环配对页。45 个采样点写入 iPad 模拟器的一条 `PKStroke`，应用收到 45 次通知。读回压力 0–0.979、仰角 0.796–1.406 rad、方位角 0–3.081 rad。原生 Pencil 事件计数 0。检查二维码显示、链接片段清除、撤销配对和旧端口关闭。测试未向局域网开放端口。
- 使用两台全新 iPad 模拟器分别运行原生 WKWebView 和 Input Lab。WebKit 在正式配对页上发送合成手指事件和合成笔事件。最终只有一条 33 点笔迹，收到 33 次通知，压力范围 0–0.923、仰角 0.754–1.267 rad、方位角 0–3.106 rad。两台设备均回收。此项不包含实体触控笔、硬件指针捕获和跨设备局域网。
- Chromium 和 WebKit 的 Studio 检查覆盖设备添加、编辑、移除、拖动、缩放、适配视口、时间线与窄屏布局。新服务端口和新浏览器上下文下，布局、选中设备及缩放保持一致。启动后立即画笔输入、撤销、控件点击、合成源切换与停止均在实际模拟器中检查。
- 正常停止 iPad 返回 `stopped`。在另一个专用 iPhone 模拟器中主动终止测试 App，得到 `APP_EXITED`。两侧均有 `cleanup: complete`。
- 可移植 Skill 在带空格的中文路径中解压。CLI 与 MCP 验证 19 项工具、同项目身份、重试去重和输入授权。Codex 本机重新加载后检测到一个启用中的 AppLoop。其他 Skill 宿主没有逐一实测。

## 如何复验

从仓库根目录执行。第一组检查控制层、协议、原生插件编译与格式，不采集物理输入。

```sh
python3 -B -m unittest discover -s tests
bash providers/ios-camera/test.sh
bash providers/pencil/test.sh
python3 -B providers/live-host/test_live_host.py
node --check studio/studio.js
node --check providers/pencil-pad/assets/pad.js
```

控制层 178 项、媒体宿主 8 项测试通过。另有 AVFoundation 帧与音频样本、本地传输、Pencil 几何与命令校验以及两份前端脚本的语法检查。

第二组需要 Xcode 和可用的模拟器 runtime。按顺序运行，每组自行创建和回收设备。保留输出 JSON 可以对照计数。下列命令全部使用合成输入。

```sh
python3 -B integration/p2/live_receipts.py
python3 -B integration/p2/capture/check.py
ci/check-inputs.sh
out="$(mktemp -d)"
ci/check.sh "$out" scan-login scan-success scan-blank
```

扫码回归覆盖本地 HTTP 500 后恢复、成功扫码和空白帧。三个场景的 20 条断言与 JUnit 结果均通过，设备均完成清理。在 [Studio 浏览器测试](../integration/studio/README.md) 中，默认模式只检查本地页面，另可用 `--webkit` 测试 WebKit 的同源请求和布局。`--simulator` 额外启动一台 iPad 模拟器并验证配对送达。Playwright 仅用于开发验收，随包运行时不依赖它。

单独验证 Apple 的浏览器引擎时执行 `python3 -B integration/studio/ipad/check.py`。它使用两个 iPad 模拟器和本机回环服务，默认关闭声音与画面采集，无需第三方 Python 包。

## 并行开发的接口

本阶段用 25 个独立 Git Worktree 分离主流程、适配器、测试和交付。合并时按以下可观察的结果验收。

| 责任 | 入口 | 对外结果 |
|---|---|---|
| 会话、租约、清理 | `apploop/sessions.py`、`session_worker.py`、`session_protocol.py` | 项目作用域、请求去重、事件序号、终态和回收结果 |
| 本机输入与转发 | `providers/live-host`、`apploop/live.py` | 有界音视频流、权限、代次和送达统计 |
| 应用内适配 | `providers/ios-camera`、`providers/pencil`、`providers/ios-ui` | AVFoundation 样本、预览层、PencilKit 文档、控件标识和回执 |
| 画布和配对 | `studio/`、`apploop/studio.py`、`studio_layout.py`、`pairing.py`、`providers/pencil-pad` | 本地画布、独立 App 窗口、设备配置、短时配对和撤销 |
| Agent 和 CI | `skills/apploop`、`apploop/session_commands.py`、`apploop/mcp.py`、`ci/` | 同一会话可由 CLI、Skill 或 MCP 驱动，合成输入可无人值守执行 |
| 独立验收 | `examples/input-lab`、`integration/p2`、`integration/studio` | 应用侧读回、像素变化、双设备隔离和真实浏览器流程 |

本期交付针对 iOS 模拟器里的授权 Debug App。Android、真机设备管理、蓝牙、发行签名、商店发布和系统级手写输入仍不在本期验证范围内。
