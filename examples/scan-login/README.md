# ScanLogin 示例应用

原生 SwiftUI 扫码登录示例，零第三方依赖，不包含任何 AppLoop SDK 或测试状态文件。

## 功能说明

- 相机采集：标准 `AVCaptureSession` + `AVCaptureVideoDataOutput`（`kCVPixelFormatType_32BGRA`），通过 Vision（`VNDetectBarcodesRequestRevision1`、`usesCPUOnly = true`、`.up` 方向）解码二维码，解码成功后停止采集。
- 网络登录：通过 `URLSession` 向环境变量 `APPLOOP_LOGIN_URL` 指定的完整地址发送 `POST` 请求，JSON Body 为 `{"code":"<decoded text>"}`。
- 状态与无障碍标识：
  - `scanButton`：初始可见，点击后隐藏并进入扫描态。
  - 空白帧不触发 HTTP，保持扫描态。
  - `loadingIndicator`：仅在 HTTP 请求进行中显示。
  - `loggedIn`：HTTP 2xx 成功后显示。
  - `retryButton`：HTTP 失败后显示并隐藏 `loadingIndicator`，点击可重新扫描。

## 构建（仅编译，不启动模拟器）

修复版（默认）：

```bash
xcodebuild -project examples/scan-login/ScanLogin.xcodeproj \
  -scheme ScanLogin -configuration Debug -sdk iphonesimulator \
  -destination 'generic/platform=iOS Simulator' \
  -derivedDataPath /tmp/scanlogin-fixed CODE_SIGNING_ALLOWED=NO
```

缺陷版（HTTP 5xx 时停留在 `loadingIndicator` 不展示 `retryButton`）：

```bash
xcodebuild -project examples/scan-login/ScanLogin.xcodeproj \
  -scheme ScanLogin -configuration Debug -sdk iphonesimulator \
  -destination 'generic/platform=iOS Simulator' \
  -derivedDataPath /tmp/scanlogin-buggy CODE_SIGNING_ALLOWED=NO \
  SWIFT_ACTIVE_COMPILATION_CONDITIONS=APPLOOP_BUGGY
```
