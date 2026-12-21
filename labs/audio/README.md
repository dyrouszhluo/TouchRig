# P05 · 录音链路独立实验 (`labs/audio`)

本包实现 P05 录音链路的独立实验：遵守 `Input v1`（`prepare` / `start` / `stop`，返回实际送达层、订阅状态与计数），提供零外部依赖的纯 Swift WAV 编解码、FFT/Goertzel 频谱分析、Recorder 与 Engine Tap 适配层、权限拒绝与中断处理、以及双路不同频率合成 WAV 并行隔离测试。

## 复现命令

```bash
swift test --package-path labs/audio
swift run --package-path labs/audio audio-probe
```

（在受限沙盒环境中如遇 Clang/SwiftPM 模块缓存权限限制，可加 `CLANG_MODULE_CACHE_PATH=/tmp/clang-module-cache SWIFTPM_MODULECACHE_OVERRIDE=/tmp/swift-module-cache` 与 `--disable-sandbox`。）

## 环境版本

- macOS 27.2.1 (26B131)
- Xcode 27.3 (27C47)
- Apple Swift 6.4.4 (`arm64-apple-macosx27.2.0`)
- 外部依赖：无

## 预期与实测对比

| 用例 | 预期 | 实测 | 结论 |
|---|---|---|---|
| Recorder 440 Hz WAV（44.1 kHz → 16 kHz） | 时长 0.5s，主频 440 ± 5 Hz，不开实体麦 | 时长 0.5s，主频 440.19 Hz，`openedHardwareMic: false` | 通过 |
| Engine Tap 880 Hz WAV（512 帧/块） | 时长 0.5s，主频 880 ± 5 Hz，回调 ≥ 15 次 | 时长 0.5s，主频 879.80 Hz，16 次回调 / 8000 帧 | 通过 |
| 静音 WAV（Recorder + Engine） | `isSilent: true`，RMS ≈ 0，无误检频率 | `isSilent: true`，`rmsAmplitude: 0`，时长 0.5s | 通过 |
| 未授权 / 拒绝权限 | 拒绝启动、抛出 `permissionDenied`，不开麦 | `.denied` 与 `.undetermined` 均抛出 `permissionDenied` | 通过 |
| 中断与恢复 | 中断态不误报正常停止，恢复后可续传并保留中断计数 | 中断后 `stop()` 保持 `.interrupted`；恢复后完成 0.5s 且 `interruptions: 1` | 通过 |
| 双路合成 WAV 并行隔离（440 Hz vs 1000 Hz） | 两路主频各自准确，交叉频率幅值 < 0.01 | A=440.19 Hz（1000 Hz 串音 1.03e-6），B=1000.00 Hz（440 Hz 串音 1.09e-15） | 通过 |

## 脱敏证据摘要

- `swift test --package-path labs/audio`：6/6 用例通过（0.137s）。
- `audio-probe` 输出仅包含会话 ID、送达层、状态计数、频谱数值与相对文件名，不包含本机绝对路径或敏感信息。

## 未覆盖项与局限

- 本包为进程内合成 PCM 适配（`in_process_recorder_adapter` / `in_process_engine_tap_adapter`），**替身通过仅代表本卡独立测试通过**。
- 未开启真实麦克风、未修改 Mac 全局音频输入设备、未在 iOS Simulator 上验证原生 Sound Input / `AVAudioSession` 真实硬件路由与系统权限弹窗。
- 跨进程音频通道与多模拟器设备级虚拟音频隔离需在后续联调（如 G02）中单独验证。
