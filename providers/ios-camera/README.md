# iOS Simulator 实时媒体与回放

P2 交互会话通过 [Studio 或 CLI](../../docs/09-p2.md) 启动。实时 TCP 通道使用内存传送音视频，磁盘回执只含状态、格式和计数。以下命令只使用合成素材、两个检查各自创建一台临时设备。

```sh
python3 integration/p2/live_receipts.py
python3 integration/p2/capture/check.py
```

第一个检查验证两个独立的采集会话。第二个检查用同一个 `AVCaptureSession`，先挂接预览层，加入视频和音频输入，再分别加入对应输出。测试覆盖两条独立连接、暂停、移除视频输出、预览层解绑和重新绑定，以及只用预览层消费视频时的画面变化。它在应用内采样像素，输出仅包含变化次数和颜色覆盖量。

一个 App 进程中同时支持一条活跃的视频流和一条活跃的音频流，每种媒体最多接一个对应的数据输出。可在一个会话里使用两种媒体，也可分会话启动。`AVCaptureVideoPreviewLayer` 通过主线程更新的图层显示最新帧，遵循 `videoGravity`。有可用的数据回调时视频送达数以回调为准。仅预览时以成功更新图层为准。状态里的 `videoLayer` 区分这两种情况。系统相机硬件、拍照、录制、任意设备格式、完整元数据和系统级权限模拟不在交付范围内。

## 独立构建和兼容回放

插件只在显式加载的 iOS 模拟器测试 App 进程内工作。Swift 代码可使用 `AVCaptureDevice.default(for: .video)` 或查找后置广角设备，再加入 `AVCaptureDeviceInput`、`AVCaptureVideoDataOutput`，并在 delegate 队列接收 BGRA 样本。先加输入，再加一个视频输出。插件对虚拟设备和会话提供测试替身，不需要修改 App 的链接配置。

在 Apple Silicon、Xcode 27.3 上从仓库根目录执行：

```sh
bash providers/ios-camera/test.sh
```

此命令在临时目录编译模拟器动态库并核对 Mach-O 平台，在 macOS 运行独立帧源测试。覆盖帧长校验、顺序、重播、原子替换、断流和恢复。

集成时使用 AppLoop 的专用设备和自有调试 App。构建目录使用宿主绝对路径：

```sh
bash providers/ios-camera/build.sh "$PWD/build/AppLoopCamera.dylib"
```

启动进程时设置 `SIMCTL_CHILD_DYLD_INSERT_LIBRARIES` 指向该库，并设置 `SIMCTL_CHILD_APPLOOP_CAMERA=1`。默认匹配 `dev.apploop.scanlogin`，其他自有测试 App 要额外设置 `SIMCTL_CHILD_APPLOOP_TARGET_BUNDLE` 为实际 bundle ID。

| 文件 | 用法 |
| --- | --- |
| `Documents/apploop-camera.json` | 加载后写入。会话 `startRunning` 且存在可用回调或预览层时 `ready` 为真。每次 delegate 返回后累加 `delivered`。 |
| `Documents/apploop-camera.bgra` | 连续排列的原始帧。每帧 640×480，每行 2560 字节，格式 BGRA。 |
| `Documents/apploop-camera.play` | 原子写入空文件开始回放。原子替换此文件可从第一帧重播。内容为 `live` 时切换实时输入。 |
| `Documents/apploop-live.bgra` | 实时模式下重复原子替换该文件，每份只包含一帧。连续两秒内没有新帧时报告 `stream_stalled`。 |

状态 `waiting_for_session` 表示插件已加载。会话开始后无消费者为 `not_subscribed`。收到回放标记但片源不存在为 `replay_missing`。样本到达层为 `AVCaptureVideoDataOutputDelegate`，App 后续的解码和业务断言由集成场景验证。

上述编译和帧源测试无需启动模拟器 App。这些离线测试不触发摄像头或麦克风授权。验证真实回调和预览请使用页面开头的模拟器检查。

## 合成麦克风输入

设置 `SIMCTL_CHILD_APPLOOP_AUDIO=1` 可将合成 PCM 包送至 `AVCaptureAudioDataOutput` delegate。音频会话使用默认音频设备，一个音频输入和一个音频输出。音频不依赖视频开关。

## 独立模拟器验收

从 AppLoop 仓库根目录执行：

```sh
python3 providers/ios-camera/verify.py
```

命令使用 AppLoop 的设备租约新建并回收专用 iOS 模拟器。探针通过设备发现找到测试相机，以固定 BGRA 首像素验证回放，再由媒体宿主以合成源连续发送视频帧和 440 Hz PCM。验收同时检查探针收到的样本和插件送达计数。

仅在获准短时使用两路真实输入后，运行以下内存中继检查。授权由 macOS 处理。不要把运行结果与下方的旧文件回放模式混淆。

```sh
python3 integration/p2/live_receipts.py --device both --allow-device
```

此检查保留两路计数和媒体格式。旧版 `verify.py` 的物理设备选项会在临时设备中创建采集文件，P2 会话与内存中继检查不走该路径。

## 旧版文件回放的音频格式

音频文件每次原子替换一个 16 kHz 单声道 PCM16 LE 包，最长一秒。插件按最新包交付，生产者比消费者快时可能跳过中间包。宿主单元测试验证 PCM 样本格式和原始字节。

## 本地 TCP 实时输入

为同一个目标 App 进程设置 `SIMCTL_CHILD_APPLOOP_MEDIA_PORT` 和
`SIMCTL_CHILD_APPLOOP_MEDIA_TOKEN`。端口范围为 1–65535，令牌必须为
64 个小写十六进制字符。仍使用 `SIMCTL_CHILD_APPLOOP_CAMERA=1` 和
`SIMCTL_CHILD_APPLOOP_AUDIO=1` 分别启用相机与麦克风。两个开关均可在宿主片源关闭时启用，
App 可先启动两个独立会话并订阅原有 delegate。

插件通过单个 `127.0.0.1` TCP 连接发送 ASCII 握手 `APPLOOP/2 <token>\n`，
其中 `\n` 为换行字节。宿主随后交错发送视频和音频，每包由 1 字节类型、
4 字节大端长度、指定长度的数据组成。

| 类型 | 数据 |
| --- | --- |
| `G` | 8 字节大端连接编号，范围 1–2⁵³−1。宿主在认证后发送，插件清空队列并重置统计。 |
| `V` | 640×480 BGRA，长度固定为 1,228,800 字节 |
| `A` | 16 kHz 单声道有符号小端 PCM16，长度为 2–32,000 字节且为偶数 |

视频在内存中保留最新帧。音频按到达顺序出队，最多缓存 50 包且总长不超过
32,000 字节。超限时先丢弃最旧的包。连接可在宿主关闭两路输入时保持空闲。
断开、格式错误或一个包在三秒内未收完整时，插件清空队列并尝试重新连接。
实时包到达会触发分发。每路 delegate 最多同时处理一个包，回调返回后继续读取积压的包。视频预览与数据回调并存时，主线程最多排队一次预览更新。
TCP 模式不读取回放标记或媒体文件，只将统计回执写入 Documents。
两项媒体环境变量均省略时，独立宿主仍可使用旧版
`SIMCTL_CHILD_APPLOOP_STREAM_PORT` 和 `SIMCTL_CHILD_APPLOOP_STREAM_TOKEN`。
如果设置了 RuntimeKit 的 `SIMCTL_CHILD_APPLOOP_STREAM_KEY`，则忽略这组旧版媒体配置。
没有媒体配置时继续使用文件回放模式。显式媒体配置不完整、格式错误或与 RuntimeKit
共用同一端口时，报告 `invalid_stream_configuration`。

`ready` 表示 App 会话已订阅对应回调。`waiting_for_frames` 表示已连接且尚未收到对应媒体。
`received` 和 `dropped` 分别记录收到的完整包和丢弃的包，`delivered` 在 delegate 返回后累加。`queueDropped`、`disconnectDropped` 和 `deliveryDropped` 分别记录队列溢出、断开时未交付和交付失败。
`connection` 用于将回执与宿主当前片源匹配。
测试脚本使用本机环回连接校验分段收包、队列边界和重连，无需启动模拟器或访问物理设备。
