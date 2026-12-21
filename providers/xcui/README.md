# XCUITest 无障碍桥接

在 AppLoop 已租用的模拟器上安装、启动被测 App 后，传入同一个模拟器 UDID 和 App bundle ID。

```python
from apploop.xcui import XCUISession

with XCUISession(device.udid, bundle, work, cancelled) as ui:
    hit = ui.request("hittable", "scanButton")
    if hit["ok"] and hit.get("check", {}).get("reason") == "hittable":
        result = ui.request("tap", "scanButton")
```

独立 UI 测试 Runner 使用 `XCUIApplication(bundleIdentifier:)` 查询前台 App 的无障碍树。测试计划不声明被测 App 安装路径。桥接不会调用测试目标的 launch、activate 或 terminate。目标不在前台时报告 `ready: false`。保持 UI 会话打开直到场景完成，退出会话后由 device lease 回收模拟器。

`hittable` 检查唯一匹配的元素是否启用且 `isHittable`。响应的 `ok` 表示桥完成了查询，`check.reason` 给出命中结果。标题宽度需要通过进程内 UIKit 检查。

`ui.request("typeText", "searchField", text="Sample item")` 点击聚焦文本控件并输入合成测试数据。`ui.request("swipe", "resultsList", direction="up")` 在指定元素上执行一次滑动。两个请求均要求精确且唯一的无障碍标识和可交互的元素。操作响应通过 `ok` 报告是否成功执行，需要界面状态时再发送 `snapshot`。

测试 Runner 与 Python 通过带会话 token 的本机 TCP 连接交换 JSON。构建日志和 XCTest 结果留在私有 run 工作目录中。诊断文件不属于导出证据。

仅验证 Runner 编译，不启动模拟器。

```sh
xcodebuild build-for-testing -project providers/xcui/Bridge.xcodeproj \
  -scheme AppLoopBridge -sdk iphonesimulator \
  -destination 'generic/platform=iOS Simulator' \
  -derivedDataPath "$(mktemp -d)" CODE_SIGNING_ALLOWED=NO
```
