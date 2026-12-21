# AppLoop Media Host (`providers/media`)

零第三方依赖的 macOS Swift 媒体宿主工具，用于为 iOS 模拟器提供离线 QR / 空白 BGRA 帧、合成 WAV/PCM 音频、图片/视频转码以及实时合成/设备流。

## 编译

```bash
providers/media/build.sh /tmp/apploop-media
```

编译产物自动通过链接器将 `Info.plist`（含 `NSCameraUsageDescription` 与 `NSMicrophoneUsageDescription`）嵌入 `__TEXT,__info_plist` 段。

## 用法

```bash
# 生成 640x480 BGRA QR 帧（--code - 生成空白帧）
/tmp/apploop-media generate --code "apploop-login-ok" --output /tmp/frame.bgra
/tmp/apploop-media generate --code "-" --output /tmp/blank.bgra

# 生成 16kHz 单声道 16-bit LE 合成音频（支持 .wav / .pcm）
/tmp/apploop-media audio --output /tmp/tone.wav --seconds 1.0 --freq 440
/tmp/apploop-media audio --output /tmp/tone.pcm --seconds 0.5

# 静态图片或视频帧转为 640x480 BGRA
/tmp/apploop-media convert --input /path/to/photo.png --output /tmp/frame.bgra
/tmp/apploop-media convert --input /path/to/clip.mov --time 0.5 --output /tmp/frame.bgra

# 实时合成时间戳 QR 帧 + 单包 16kHz PCM16 LE（原子替换）
/tmp/apploop-media live --output /path/to/apploop-live.bgra --seconds 2 --fps 5

# 真实摄像头/麦克风模式（必须显式传入 --allow-device 且仅在本地授权后使用）
/tmp/apploop-media live --mode device --allow-device --output /path/to/apploop-live.bgra --seconds 5
```
