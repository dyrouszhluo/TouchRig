# 本地 iOS 冒烟检查

在项目目录运行：

```sh
apploop scenario list
apploop scenario run ios-smoke
```

`ios-smoke` 自动选择唯一发现的 Xcode 项目或工作区及 scheme，用 Debug 配置构建 iOS Simulator 应用，并在临时模拟器上启动，等待前台窗口。需要 Xcode、iOS Simulator runtime 和可构建的应用 scheme。

多个 scheme 或需要验证具体操作时，创建 `.apploop/smoke/login-smoke.json`：

```json
{
  "version": 1,
  "app": {"path": "Demo.xcodeproj", "scheme": "Demo"},
  "steps": [
    {"expect": {"visible": "loginButton"}},
    {"tap": "loginButton"},
    {"expect": {"absent": "loginButton"}}
  ]
}
```

```sh
apploop scenario run login-smoke --export ./smoke-results
```

请用 UIKit 或 SwiftUI 的 accessibility identifier 标识控件。`visible`、`absent` 和 `tap` 场景默认先使用进程内 UI 桥接。如果进程内桥接无法观察需要的标识，AppLoop 使用 XCUITest 附加到同一个前台 App。可在 JSON 中指定 `"driver": "xcuitest"`，直接使用 XCUITest。每个步骤最多发送一次 tap。AppLoop 检查最初启动的进程是否仍在运行，并在该进程退出时将运行标记为错误。

检查 UIKit 按钮的触摸落点和单行标题的宽度，可将以下步骤加入同一份场景文件。

```json
[
  {"expect": {"hittable": "bookmarkButton"}},
  {"expect": {"notTruncated": "pageTitle"}}
]
```

- `hittable` 用前台窗口的 UIKit `hitTest` 检查指定 `UIControl` 的中心，要求中心的命中视图是该控件本身。它检查禁用的控件、祖先的交互状态和其他窗口的遮挡。检查不会发送触摸或触发按钮回调。进程内的 `tap` 继续使用程序化激活。验证点击效果时，可在 `hittable` 后添加 `tap` 和结果断言。
- `notTruncated` 测量标准单行 `UILabel` 当前字体和内容占用的完整宽度，并与布局可用宽度比较。把标识设在标签本身。只有缩小字体或压缩字距才能尝试容纳、标签被父视图裁切、使用多行或自定义绘制时，报告为无法判定。
- `auto` 场景包含任一检查时，全程使用进程内桥接。显式 `xcuitest` 支持 `hittable`，按元素是否启用以及 XCUITest 能否计算命中点判断，命中点可在元素内任意位置。`xcuitest` 与 `notTruncated` 同时配置会返回配置错误。

CLI 的 JSON 和 MCP 的 `apploop_run_report` 都在断言的 `details` 给出 `status` 和 `reason`。标签有可用度量时，还会给出以点为单位的 `requiredWidth` 和 `availableWidth`。这些字段只包含固定状态和度量，不包含标题、控件标识或覆盖物的类名。`indeterminate` 会使断言失败。

报告通过 `inputs.driver` 记录使用的驱动。条件轮询的等待窗口为 15 秒，首次 XCUITest 构建和连接需要额外时间。XCTest 日志和诊断保存在私有运行目录中，DerivedData 在运行结束后清理。导出的时间线记录声明的检查，真机、后端和其他页面行为需另行验证。默认不截图。确认画面可以导出后，可在自定义 JSON 中添加 `"allowScreenshot": true`。

使用 `--parent-run` 关联失败时，按[修复复验与交接规则](agent-handoff.md)检查 `fixCheck`。场景本身通过并不保证此前失败的用户要求已经满足。
