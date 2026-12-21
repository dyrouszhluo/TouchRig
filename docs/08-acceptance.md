# AppLoop Skill 首版验收

> 以下为 P1 时点的记录。P2 新增十个会话工具、实时输入和 Studio，见 [P2 验收](10-p2-acceptance.md)。

2026-12-20 在 Apple Silicon Mac、Xcode 27.3 (27C47)、iOS 27.3 Simulator 上执行。控制层使用系统 Python 3.9.6。独立 MCP 客户端使用 Python 3.12 和 MCP SDK 1.30.0。日常运行不依赖模型密钥或 Python 第三方库。

## 交付范围

首版把已有 Coding Agent 接到本地构建和验证流程。用户提供受信任的 iOS 工程，Agent 负责修改业务代码。AppLoop 负责编译、启动、输入、断言、回收与举证。通用工程可以先验证前台窗口，再用 accessibility identifier 描述交互。扫码用例另要求应用通过支持的 AVFoundation 路径读取视频，向指定的本地测试端点发送解码内容。

| 原任务 | 实际交付目录 | 结果 |
|---|---|---|
| A01、A02 | `bin/apploop`、`apploop/{cli,mcp,catalog}.py` | CLI 与 stdio MCP，共 9 个 MCP 工具，支持单独编译 |
| A03、A04 | `skills/apploop`、`tools/package_skill.py`、`ci` | 可移植 Skill 和本地批量 CI。Codex 重新扫描后识别并启用该 Skill |
| B01、B02、B03 | `apploop/{build,build_product,device,core,worker}.py` | 构建、可持久保存的应用包、独占模拟器、幂等提交、取消及故障回收 |
| B04 | `providers/ios-camera`、`providers/media` | 自有 Debug 模拟器应用按进程载入测试组件。回放 BGRA 和合成音频，经原数据输出回调接收 |
| S01、S02 | `apploop/{scenarios,smoke,runner,xcui}.py`、`providers/{ios-ui,xcui}` | 场景、进程内 UI 检查和 XCUITest 驱动 |
| S03、S04、S05 | `apploop/{login,reports}.py`、`examples/scan-login` | 本地登录服务、时间线、JSON、JUnit、可复现的扫码工程 |

首版采用短生命周期的 CLI、stdio MCP 和独立工作进程。CLI 与 MCP 共享 Python 执行层，使用本机文件锁和原子写入存储状态。相同 `APPLOOP_HOME` 和项目根目录可共享运行记录。设备串行使用，任务不依赖宿主连接保持在线。常驻服务、Unix socket 和画布仍在规划中。这里的运行报告只覆盖显式检查的行为。

## 端到端验收

### G03 · 切换入口

- 通过真实 MCP SDK 协商协议 2025-06-18，对比工具清单和项目身份。MCP 提交后，CLI 重用相同参数和请求 ID 返回同一运行。修改参数并复用 ID 得到 `REQUEST_CONFLICT`。两端读取的报告一致，分片产物长度匹配，越界文件名被拒绝。
- CLI 和 MCP 可单独构建持久的 `ScanLogin.app`。故意在第 305 行引入类型错误，两端均返回 `ScanLogin/ContentView.swift`、行号 305、退出码 4 和原始构建状态 65。
- 从 CLI 提交任务，等临时模拟器创建后通过 MCP 重复取消同一任务，报告 `CANCELLED`，退出码 5。单独终止另一个已获得设备的工作进程，查询时识别 `WORKER_LOST`，退出码 4。两次均完成定向回收，其余设备清单保持一致。强制中断复测还确认该任务的构建缓存、临时输入和 UI 动态库已清理，证据目录保留。
- 只在能核对运行的设备标识和随机名称时尝试崩溃回收。进程在设备创建与保存标识之间被强制终止时，可能留下设备。无法确认归属时报告清理失败。恢复由后续读取触发。

### G04 · 复现缺陷

随包 ScanLogin 通过相机回调接收像素，应用自己识别二维码并向本机端点发起 POST。服务返回 HTTP 500。缺陷版扫码成功且请求恰好一次，随后没有显示重试按钮，加载状态仍然可见。CI 退出码为 1，JUnit 记录 7 项中 2 项失败。修复版保留相同断言，7 项通过。缺少相机插件的测试副本返回 `MISSING_PROVIDER` 和退出码 3，送达计数为 0。

### G05 · 独立 Agent 修复与复验

从扫码样例制作独立工程，将缺陷改成无条件触发，去掉编译变体开关，三个场景改为指向工程内的 `ScanLogin.xcodeproj`。只给执行 Agent 故障描述、项目与打包的 Skill。该 Agent 先复现，再在业务代码的 HTTP 5xx 分支增加一行失败状态赋值。修复前后没有改动测试或场景文件。用新的请求 ID 复跑并关联原报告，7 项全部通过。

从 ZIP 解压到带空格和中文的目录，通过 MCP 复验。另复制修复后的全部 10 个版本管理文件到新目录，使用独立状态目录运行 CI。逐文件摘要匹配，扫码报告标记 `sample=false`，MCP 与 CI 的输入源码摘要一致。相机送达层为 `AVCaptureVideoDataOutputDelegate`。内置演示截图与独立工程的报告分开保存。

| 回归场景 | 预期 | 断言 |
|---|---|---|
| `scan-login` | HTTP 500，恰好一次请求，显示重试，结束加载 | 7/7 |
| `scan-success` | HTTP 200，恰好一次请求，进入登录成功状态 | 7/7 |
| `scan-blank` | 空白帧保持扫描，无请求 | 6/6 |

## 设备输入实测

- **普通项目**　独立工程 `ios-smoke` 成功。另用纯 SwiftUI 界面运行 XCUITest，找到并点击扫码按钮，读到重试按钮。该检查只验证 UI。
- **相机与音频**　独立探针记录 10 个视频样本、9 个合成音频包，已知 BGRA 像素和 440 Hz 音调符合预期。未打开 Mac 摄像头、麦克风，未验收真实授权弹窗、完整相机预览或连续录音质量。
- **相册**　新建专用模拟器并导入随机标记的图片。XCUITest 操作系统 PHPicker，取消回传 0 项，点选回传 1 项，应用解码的像素标记与导入内容一致。两次直接读库权限均为 `notDetermined`。本次仅验证单张图片的选择。
- **Pencil**　iPhone 18 Pro、iPad Pro 11 英寸 M5 模型均通过应用内轨迹回放与 PencilKit 文档验证。iPad 手指拖动记录 50 个直接触摸样本、0 个 Pencil 样本。未验证系统原生 Pencil 压感、倾角和悬停。
- **平台范围**　未在真机、Android、其他 Agent 宿主或远端 CI 上验收。蓝牙、无限画布和签名分发属于后续阶段。首版未公开发布。

## 复现

在仓库根目录运行以下命令。设备检查逐项执行，首次启动模拟器需要额外时间。业务工程接入方式见 [使用指南](07-usage.md)，MCP 客户端示例见 [入口一致性检查](../integration/p1/README.md)。

```sh
python3 -B -m unittest discover -s tests
bash integration/p0/check-local.sh
bash providers/ios-camera/test.sh
bin/apploop doctor --json
bin/apploop scenario run offline-check --json

out="$(mktemp -d)"
# 缺陷版约定返回 1
bin/apploop scenario run scan-login --variant buggy --export "$out/before" --json
bin/apploop scenario run scan-login --variant fixed --export "$out/after" --json
bash ci/check.sh "$out/demo"
python3 providers/ios-camera/verify.py
python3 -B labs/photos/run_picker_ui.py "$out/picker"
bash labs/pencil/run.sh "$out/pencil"
```

主测试集 112 项通过。P0 本地检查另有 4 项条件编译、4 项控制接口、5 项离线图库、6 项音频和 4 项帧传输测试通过。默认跳过需要显式开启的 PhotoKit 设备用例，前期设备结果见 [P0 记录](06-p0.md)。系统 PHPicker 界面测试单独执行。

P0 与后续实现按独立工作树拆分，开发和修复主要由 GPT-6 Luna、GPT-6.2 Sol 与本地 Gemini Neon 低推理档完成，主模型负责集成、故障注入测试和验收。没有统一计费数据，未估算节省比例。
