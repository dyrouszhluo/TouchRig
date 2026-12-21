# TouchRig Studio 与输入会话

`APPLOOP` 指向 Skill 中 `scripts/apploop` 的绝对路径，`PROJECT` 是用户授权的项目根目录。开发时用固定场景做前后回归，用会话观察交互中的 App。只需要场景时无需打开 Studio。

## 双端演示

仅在用户需要查看内置示例时，使用 `"$APPLOOP" canvas --mobile-demo "$AVD"`，或双击 Skill 中的 `AppLoop Mobile Lab.command` 选用 `AppLoop_API_35`。需要预缓存的 Android Lab 依赖和可用的 iPad 模拟器。演示从临时目录离线构建，展示 Android 屏幕与 iPad 应用窗口。Android 自动刷新需要主动开启。选“双端回归”可用相同的登录与恢复场景验证两端，运行时会重置示例状态。

点击“结束演示”或按 Control-C 后检查启动窗口报告的回收结果。15 分钟的时限从画布启动开始。普通 `canvas` 沿用持久会话机制。演示结果单独说明，不能推断实际项目状态。

## 开始或接管

```sh
"$APPLOOP" --project "$PROJECT" describe --json
"$APPLOOP" --project "$PROJECT" session list --json
"$APPLOOP" --project "$PROJECT" session devices --json
REQUEST_ID="$(uuidgen)"
"$APPLOOP" --project "$PROJECT" session start --path MyApp.xcodeproj \
  --scheme MyApp --model ipad --preview --request-id "$REQUEST_ID" --json
```

- 优先接管用户指定的同项目会话。核对 `projectId`、`engineId`、`session.id` 和目标 App。新建会话可指定项目内 `.xcodeproj` 或 `.xcworkspace` 与 scheme。仅当用户要用内置示例时，用 `--demo` 替换 `--path` 和 `--scheme`。构建会执行项目代码。
- 启动即返回 `session.id`。记为 `SESSION_ID`，每 1–2 秒查一次 `status`，直到 `running`、`error` 或 `stopped`。冷启动可能需要几分钟。`events` 的 `after` 使用上一批最后一个 `seq`。不设置 `--preview` 也能用 CLI 读控件和输入。
- 默认 `--model iphone`，可用 `ipad`。`--ttl` 为 60–7200 秒，默认 1200。整个 `APPLOOP_HOME` 最多同时有两个活动会话。始终保留本次创建的 ID，退出或失败时清理自己启动的设备。

```sh
"$APPLOOP" --project "$PROJECT" session status "$SESSION_ID" --json
"$APPLOOP" --project "$PROJECT" session events "$SESSION_ID" --after 0 --json
"$APPLOOP" --project "$PROJECT" session snapshot "$SESSION_ID" --json
"$APPLOOP" --project "$PROJECT" session tap "$SESSION_ID" "$TARGET" --json
```

`snapshot` 返回可见控件标识。`TARGET` 取自 `receipt.visible`。点按后重新读取 App 状态，验证业务结果。服务回执的 `ok` 只说明这次命令成功。

在 Studio 的「点按目标与 UI 检查」选择控件，使用「检查点击位置」或「检查文字截断」。命令行可对同一标识发起检查。

```sh
"$APPLOOP" --project "$PROJECT" session snapshot "$SESSION_ID" --check hittable --target "$BUTTON_ID" --json
"$APPLOOP" --project "$PROJECT" session snapshot "$SESSION_ID" --check notTruncated --target "$TITLE_ID" --json
```

`apploop_session_snapshot` 传入 `sessionId`，同时提供 `check` 和 `target`。读取 `receipt.check.status`、`reason`。`passed`、`failed`、`indeterminate` 分别代表通过、失败、无法判断。可选的 `requiredWidth` 和 `availableWidth` 单位为 pt，不含标签原文。会话内只检查 UIKit 控件中心或标准单行标签，点击后的业务变化另行核实。

App 意外退出时等到终态，检查 `session.error` 和 `cleanup`。`diagnose_exit` 阶段短暂等待 macOS 生成本次诊断，避免把主动终止当成崩溃。

## 媒体和验证

优先选择合成源。`source` 每次同时替换两路，可分别选择 `off`、`synthetic` 或 `device`。相同选项也可以在 `start` 时给出，默认两路都关闭。媒体时长 1–300 秒，默认 60。`--fps` 为 1–24，默认 8。合成音调 `--tone` 为 80–2000 Hz，默认 440。合成画面 `--seed` 为 0–9999，默认 1。

```sh
"$APPLOOP" --project "$PROJECT" session source "$SESSION_ID" \
  --camera synthetic --microphone synthetic --duration 6 --fps 8 --json
```

**仅在用户授权实体采集后** 使用对应的 Mac 输入。`devices` 只读，`authorize` 是本地 CLI 请求系统权限的独立步骤，不采集。可仅选择所需的一路。每次打开物理来源都要显式传 `--allow-device`。AppLoop 实时桥只在本机内存中处理音视频，目标 App 可能会自行保存或发送数据。仅连接用户信任的 App。

```sh
"$APPLOOP" --project "$PROJECT" session authorize --camera --microphone --allow-device
"$APPLOOP" --project "$PROJECT" session source "$SESSION_ID" \
  --camera device --microphone device --allow-device --duration 5 --json
```

检查 `session.media` 同一 `generation` 的结果。`active` 包含等待授权和回执的时间。`videoReady`、`audioReady` 表示存在接收端。确认 `videoDelivered` 和 `audioDelivered` 按预期增加。`videoLayer` 区分 `AVCaptureVideoDataOutputDelegate` 与 `AVCaptureVideoPreviewLayer`，后者只证明预览层被更新。`audioLayer` 对应 `AVCaptureAudioDataOutputDelegate`。只支持模拟器中编入了相应采集逻辑的 Debug 应用。视频输出为 640 × 480 BGRA，音频为 16 kHz 单声道 PCM16LE，支持单会话双输入或分开的会话。

自然结束后先读完本轮计数，再切换来源。成功结算应满足 `videoFrames = videoDelivered + videoDropped` 和 `audioPackets = audioDelivered + audioDropped`。慢消费者可能丢帧。`MEDIA_RECEIPTS_INCOMPLETE` 表示有包尚未获确认，`MEDIA_NOT_DELIVERED` 表示至少一路没有成功交付。不要把这两种情况记成通过。Input Lab 的 `session.lab` 是应用侧累计计数。实际项目还需用控件、网络或业务断言验证效果。

## Apple Pencil 与 PencilKit

用鼠标调试时，在同一项目执行 `"$APPLOOP" --project "$PROJECT" canvas --pencil`。也可双击 `AppLoop Pencil.command` 进入演示工作区，或在 Studio 按 `Shift + P`。无需实体笔或局域网配对。本地试写只在当前页面。点 **启动 iPad 模拟器** 或选择已授权预览且画布完整可见的会话，等待 **PencilKit** 标记。左键拖动，滚轮调压，滑块调仰角和方位角，抬笔提交。拖动中按 `Esc` 取消，`⌘ / Ctrl + Z` 撤销。

用 `session status` 核对 `session.pencil.injectedStrokeCount`。内置 InputLab 还提供 `session.lab.strokeCount`、`forceMaxPermille`、`altitudeMinMrad`、`altitudeMaxMrad`、`azimuthMinMrad`、`azimuthMaxMrad`。压力按千分值，角度按毫弧度记录。面板的「应用回读」取自这些字段。鼠标模拟不会产生 UIKit 原生 Pencil 触摸。

打开当前 App 中可见的 `PKCanvasView`。查询 `session.pencil.canvasFound`。使用归一化坐标与压力 0–1，原点在画布左上角。仰角 0–π/2，方位角 0–2π，均为弧度。`time` 是从笔划开始算起的非递减秒数。以下示例只传合成点。

```sh
"$APPLOOP" --project "$PROJECT" session pencil "$SESSION_ID" \
  --action stroke --points - --json <<'POINTS'
[
  {"x":0.15,"y":0.7,"force":0.2,"altitude":1.2,"azimuth":0.2,"time":0,"phase":"down"},
  {"x":0.50,"y":0.2,"force":0.9,"altitude":0.8,"azimuth":0.6,"time":0.2,"phase":"move"},
  {"x":0.85,"y":0.7,"force":0.1,"altitude":1.1,"azimuth":1.2,"time":0.4,"phase":"up"}
]
POINTS
"$APPLOOP" --project "$PROJECT" session pencil "$SESSION_ID" --action status --json
"$APPLOOP" --project "$PROJECT" session pencil "$SESSION_ID" --action undo --json
```

- 每批最多 2,048 点。接触序列为 `down`、零个或多个 `move`、`up` 或 `cancel`。悬停单独用 `hover`、`hoverEnd`。`undo` 和 `clear` 仅处理可识别的注入笔迹。这三种管理操作（含 `status`）不传 `points`。
- 先用 `status` 核对 `receipt.canvasFound`。未找到画布时可以查询状态，画笔命令需有可用画布。
- 查 `receipt.layer`、`injectedStrokeCount` 和 `sdkPosted`。PencilKit 文档与 `AppLoopPencilPoint` 通知层的 `nativePencil` 为 `false`。不要据此声称 UIKit 收到了系统级 Apple Pencil 触摸。
- 本机工作台使用 `"$APPLOOP" --project "$PROJECT" canvas`。在单独的终端运行。与 Agent 使用相同的根目录和 `APPLOOP_HOME`。双击 Skill 中的 `AppLoop Studio.command` 会打开独立演示工作区。
- 实体 iPad 接入需要用户明确同意在可信私网开放临时书写页。Studio 里点击 **连接 iPad**，选择局域网，填写 Mac 私有 IPv4 地址并让用户用 Safari 扫码。也可本机执行 `"$APPLOOP" --project "$PROJECT" pad "$SESSION_ID" --bind 192.168.1.20 --allow-lan`。替换示例地址。等待 `Paired` 后使用 Apple Pencil 书写。默认仅监听环回。局域网使用明文 HTTP，链接默认 600 秒且受会话期限约束。及时撤销或关闭服务，切勿在聊天、日志、截图中记录链接、二维码、令牌或用户笔迹。

## 结束

```sh
"$APPLOOP" --project "$PROJECT" session source "$SESSION_ID" --camera off --microphone off --json
"$APPLOOP" --project "$PROJECT" session stop "$SESSION_ID" --json
"$APPLOOP" --project "$PROJECT" session status "$SESSION_ID" --json
```

只停媒体时用第一条。结束会话时直接执行 `stop` 并轮询至终态，核对 `cleanup: complete`。`APP_EXITED` 表示目标 App 先行退出。控制台 Control-C 关闭的是对应的 Studio 或 Pad 服务，独立会话仍须停止。

## MCP 和 CI

`"$APPLOOP" mcp serve --project "$PROJECT"` 可加 `--profile ios` 聚焦 iOS。先读 `apploop_describe` 核验协议、身份和参数。原有九项见 [CLI、CI 与 MCP](cli-ci-mcp.md)。会话工具名为 `apploop_session_` 加下表操作名。

| 操作 | 必传参数 |
|---|---|
| `devices`、`list` | 无 |
| `start` | `requestId`，按目标提供 `path`、`scheme` 或 `demo`。可选 `allowPreview` |
| `status`、`stop` | `sessionId` |
| `snapshot` | `sessionId`。检查布局时另传 `check` 和 `target` |
| `preview` | `sessionId`、`allowPreview: true` |
| `runtime`、`gatt` | `sessionId`、`operation`、`requestId`，详见[运行时](runtime.md) |
| `gallery` | `sessionId`、`asset`、`requestId` |
| `events` | `sessionId`，可选 `after` |
| `source` | `sessionId`、`requestId`、`camera`、`microphone` |
| `tap` | `sessionId`、`requestId`、`target` |
| `pencil` | `sessionId`、`requestId`、`action`，仅 `stroke` 需 `points` |

开启物理采集时在 `start` 或 `source` 中传 `allowDevice: true`。相同操作重试复用 ID 和原参数，新操作换新 ID。CLI 可用 `--request-id` 显式指定，缺省时自动生成。需要应用单帧时，须以 `--preview` 启动并显式执行 `session preview "$SESSION_ID" --allow-preview`。CLI 返回 JPEG 的 base64，MCP 返回图像内容。无人值守验收用技能目录下 `runtime/ci/check-inputs.sh`，仅开启合成源。
