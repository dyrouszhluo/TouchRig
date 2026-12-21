# P03 · 视频源与帧传输 (`labs/frames`)

独立实现的 Frame v1 视频源、Unix domain socket 传输层、假/慢消费者测试与宿主集成 CLI，零外部依赖。

## 交付内容

- `Sources/FrameKit/FrameV1.swift`: Frame v1 描述符与值类型（单路 BGRA，默认 640×480，行跨度 2560，左上原点，无镜像，SHA-256 像素摘要，`FrameConsumer` 协议）。
- `Sources/FrameKit/WireCodec.swift`: 传输层独占的 56 字节小端二进制帧头编解码（魔数 `FRM1`，版本 `1`）。
- `Sources/FrameKit/UnixSocketTransport.swift`: 私有 Unix domain socket 服务端与客户端，支持 `.reliable`（可复现回放/文件传输）与 `.realtimeDropOld`（慢消费者丢旧帧），重连递增 `generation` 并拒绝旧代帧，统计发帧/收帧/丢帧/拒旧帧/峰值常驻内存（RSS）。
- `Sources/FrameKit/ColorBarVideo.swift`: 确定性 640×480 BGRA 色条帧生成，以及基于 `AVAssetWriter` / `AVAssetReader` 的本地 `.mov` 色条视频编解码。
- `Sources/FrameKit/Metrics.swift`: 单调纳秒时钟（`CLOCK_UPTIME_RAW`）与 `mach_task_basic_info` 常驻内存采样。
- `Sources/frame-cli/main.swift`: 宿主 CLI，可将任意 640×480 BGRA 文件经本传输层送达并写出字节一致的输出文件。
- `Tests/FrameKitTests/FrameKitTests.swift`: 4 项自动化验收测试。

## 复现命令

运行完整单元测试（色条视频→快消费者、慢消费者丢帧与内存、断流重连不读旧帧、任意 640×480 BGRA 文件往返）：

```bash
swift test --package-path labs/frames
```

使用宿主 CLI 将任意 640×480 BGRA 文件经 Frame v1 传输层写出到目标文件：

```bash
swift run --package-path labs/frames frame-cli generate-sample --output /tmp/in.bgra --frame-index 42
swift run --package-path labs/frames frame-cli transport-file --input /tmp/in.bgra --output /tmp/out.bgra
cmp /tmp/in.bgra /tmp/out.bgra
```

## 环境版本

- OS: macOS (arm64-apple-macosx27.2.0)
- Swift: Apple Swift 6.4.4 (`swiftlang-6.4.4.3.6`, `clang-2100.5.3.3`)
- Dependencies: 无外部依赖（仅 Foundation / CryptoKit / AVFoundation / CoreVideo / Darwin）

## 预期与实测

- `swift test --package-path labs/frames`: 4/4 通过（0 失败，6.57s）。
  - `testColorBarVideoToFastConsumer`: 12 帧本地 H.264 `.mov` 色条视频解码为 640×480 BGRA（stride 2560），序号、单调时间戳与 SHA-256 像素摘要逐帧一致，0 丢帧。
  - `testSlowConsumerDropsOldFramesAndRecordsMemory`: 慢消费者（50ms/帧）在 `.realtimeDropOld` 模式下触发丢旧帧（`droppedFrames > 0`），收到帧序号严格递增、时间戳单调、像素摘要一致，并记录峰值 RSS。
  - `testDisconnectReconnectDoesNotReadOldFrames`: 断流重连后服务端递增 `generation`（1→2），客户端拒绝旧代帧（`rejectedStaleFrames == 1`），只消费新代帧。
  - `testArbitraryBGRAFileTransportRoundtrip`: 1,228,800 字节 640×480 BGRA 文件经 socket 往返字节完全一致。
- `frame-cli transport-file`: 实测 1,228,800 字节往返 `identical: true`，`cmp` 退出码 0，峰值 RSS 约 10.09 MB。

## 未覆盖项与局限

- 仅实现宿主内私有 Unix domain socket 传输与假/慢消费者替身；未在 iOS Simulator App 容器内实测跨容器 socket 可达性或回环认证降级（留待 G01 联调）。
- 未实现 mmap 环形缓冲区与 NV12 像素格式（P0 仅验证单路 640×480 BGRA socket 正确性）。
- 替身测试通过仅代表 P03 本卡独立验收通过，不代表真实 App 相机回调链路已打通。
