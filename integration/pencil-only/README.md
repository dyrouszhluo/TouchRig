# PencilProbe 的 XCTest 手指对照

```sh
bash integration/pencil-only/run.sh "$(mktemp -d)/evidence"
```

默认使用 Xcode 27.3、iOS 27.3 和 iPad Pro 11 英寸 (M5)。可通过 `P07_DEVICE_TYPE=iPhone-18-Pro` 切换机型。脚本在临时目录构建 PencilProbe 和 XCTest Runner，创建专用模拟器，运行一次测试后关机并删除。此测试单独运行，技能安装包没有此入口。

XCTest 使用公开的坐标拖动，在原生 UIView 和 Pencil-only 的 PencilKit 画布上各画一条固定轨迹。通过条件是 UIKit 记录了完整的 `.direct` 按下、移动和抬起，Pencil-only 画布没有产生笔画。摘要仍分别报告 SDK、PencilKit 文档回放和系统 Pencil。

- `summary.json` 预期为 `fingerDrag: true`、`pencilOnlyCanvasStrokeCount: 0` 和 `system.result: unobserved`。
- `probe.jsonl` 含原生 UIKit 的事件类型、阶段、笔压和角度，可按 `system.direct` 检查来源。
- `stylus.json` 记录虚拟笔路径的能力判断 `unavailable`，`attempted: false` 表明本机未尝试注册。公开实验记录了未使用 Apple 私有 HID 授权的虚拟数位板被系统拒绝。本测试路径使用默认模拟器签名和公开 XCTest 手势。 [虚拟数位板实验](https://github.com/auto-mobile-oss/auto-mobile/issues/13083)
- `FingerControl.xcresult`、`test.log` 和版本文件保留构建和测试证据。

只编译测试，用于无需启动设备的检查。

```sh
xcodebuild -project integration/pencil-only/PencilControl.xcodeproj -scheme PencilControl \
  -destination 'generic/platform=iOS Simulator' \
  -derivedDataPath "$(mktemp -d)" build-for-testing
```
