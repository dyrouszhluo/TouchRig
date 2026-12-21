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

请用 UIKit 或 SwiftUI 的 accessibility identifier 标识控件。`visible`、`absent` 和 `tap` 场景默认先使用进程内 UI 桥接。如果进程内桥接无法观察需要的标识，AppLoop 使用 XCUITest 附加到同一个前台 App。可在 JSON 中指定 `"driver": "xcuitest"`，直接使用 XCUITest。每个步骤最多发送一次 tap。AppLoop 监测当前的 App 进程，并在进程意外退出时将运行标记为错误。

在搜索框中输入测试数据，然后滑动结果列表，可以使用以下步骤。

```json
[
  {"typeText": {"target": "searchField", "text": "Sample item"}},
  {"swipe": {"target": "resultsList", "direction": "up"}},
  {"expect": {"visible": "moreResults"}}
]
```

- `typeText` 点击聚焦指定的非密码文本控件，然后在当前光标或选区输入 1–256 个可打印字符。请预置空白控件或所需光标状态，并只使用合成测试数据。XCTest 私有诊断和启用的截图可能包含输入内容。
- `swipe` 在指定元素上执行一次手势。`direction` 表示手指方向，取值为 `up`、`down`、`left` 或 `right`。
- 两种操作都要求标识唯一、元素启用并可命中。使用后续断言验证输入或滑动对界面的影响。
- 场景包含 `typeText` 或 `swipe` 时，从启动开始使用 XCUITest，`hittable` 同样使用 XCUITest。此类场景与 `notTruncated` 不兼容。

检查 UIKit 按钮的触摸落点和单行标题的宽度，可将以下步骤加入同一份场景文件。

```json
[
  {"expect": {"hittable": "bookmarkButton"}},
  {"expect": {"notTruncated": "pageTitle"}}
]
```

- `hittable` 用前台窗口的 UIKit `hitTest` 检查指定 `UIControl` 的中心，要求中心的命中视图是该控件本身。它检查禁用的控件、祖先的交互状态和其他窗口的遮挡。检查不会发送触摸或触发按钮回调。进程内的 `tap` 继续使用程序化激活。验证点击效果时，可在 `hittable` 后添加 `tap` 和结果断言。
- `notTruncated` 测量标准单行 `UILabel` 当前字体和内容占用的完整宽度，并与布局可用宽度比较。把标识设在标签本身。只有缩小字体或压缩字距才能尝试容纳、标签被父视图裁切、使用多行或自定义绘制时，报告为无法判定。
- 默认 `auto` 场景包含任一检查时使用进程内桥接，包含 `typeText` 或 `swipe` 时按上述规则选择 XCUITest。XCUITest 按元素是否启用以及能否计算命中点判断 `hittable`，命中点可在元素内任意位置。`xcuitest` 与 `notTruncated` 同时配置会返回配置错误。

CLI 的 JSON 和 MCP 的 `apploop_run_report` 都在布局断言的 `details` 给出 `status` 和 `reason`。标签有可用度量时，还会给出以点为单位的 `requiredWidth` 和 `availableWidth`。这些字段只包含固定状态和度量，不包含标题、控件标识或覆盖物的类名。`indeterminate` 会使断言失败。

要检查本地数据在重启后是否保留，在写入数据的操作和检查结果的断言之间加入 `{"coldRestart": true}`。AppLoop 在同一台临时模拟器上终止 App，确认旧进程已退出且数据容器相同，再启动 App。新进程返回前台 UI 快照后，场景继续执行后续步骤。重启断言的 `details` 记录 `previousProcessExited`、`distinctProcess` 和 `sameDataContainer`，后续的 UI 断言验证数据是否实际保留。包含此步骤的场景全程使用进程内桥接，`driver` 需省略或设为 `"auto"`。

报告通过 `inputs.driver` 记录使用的驱动。条件轮询的等待窗口为 15 秒，首次 XCUITest 构建和连接需要额外时间。XCTest 日志和诊断保存在私有运行目录中，DerivedData 在运行结束后清理。导出的时间线记录声明的检查，真机、后端和其他页面行为需另行验证。默认不截图。确认画面可以导出后，可在自定义 JSON 中添加 `"allowScreenshot": true`。

使用 `--parent-run` 关联失败时，按[修复复验与交接规则](agent-handoff.md)检查 `fixCheck`。场景本身通过并不保证此前失败的用户要求已经满足。

## 局部断网与重启

`testEndpoint` 在当前场景独享的回环端口上运行一个 HTTP 测试服务。默认对 GET 返回 204。需要测试业务请求的项目在 Debug 构建中把测试客户端指向 `ProcessInfo.processInfo.environment["APPLOOP_TEST_ENDPOINT"]`。只使用合成测试数据。下面的数组可放入 `steps`，标识需与被测页面一致。

~~~json
[
  {"testEndpoint":"offline"},
  {"tap":"saveProgress"},
  {"expect":{"visible":"savedLocally"}},
  {"coldRestart":true},
  {"expect":{"visible":"savedLocally"}},
  {"testEndpoint":"online"},
  {"tap":"retrySync"},
  {"expect":{"visible":"syncComplete"}}
]
~~~

每次切换前后，应用进程内的桥接代码都对同一端口实测 TCP 可达性。只有明确的连接拒绝才确认离线。恢复必须在同一端口重新连通。进程重启后会重复观察。超时按证据不足处理。服务只在当前测试期间存在，失败时也会关闭。未接入该端点的应用可以验证数据持久化，无法据此确认其业务请求会断开或重试。此操作不会修改 Mac 全局网络，不能证明系统飞行模式、外网或其他后端已断开。

`testEndpoint` 必须先 offline 再 online，成对使用。它和 `coldRestart` 需要默认进程内驱动，不能与 `typeText`、`swipe` 或显式 `xcuitest` 混用。将系统触控和重启验证拆成独立场景。数据写入和重启后的读取断言应留在同一个场景。
