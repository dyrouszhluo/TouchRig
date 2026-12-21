# 选择 iOS Simulator 场景

## 用户项目

`ios-smoke` 用 Debug 配置构建应用，在临时模拟器上安装并启动，等待前台窗口。自动执行需要唯一发现的项目或工作区和 scheme。

多个 scheme 或需要验证 UI 操作时，创建 `$PROJECT/.apploop/smoke/login-smoke.json`：

```json
{
  "version": 1,
  "driver": "xcuitest",
  "app": {"path": "Demo.xcodeproj", "scheme": "Demo"},
  "steps": [
    {"expect": {"visible": "loginButton"}},
    {"tap": "loginButton"},
    {"expect": {"absent": "loginButton"}}
  ]
}
```

```sh
"$APPLOOP" --project "$PROJECT" scenario run login-smoke --request-id "$(uuidgen)" --json
```

选择项目根下的 `.xcodeproj` 或 `.xcworkspace`。通过 UIKit 或 SwiftUI 的 accessibility identifier 定位控件。纯 SwiftUI 应用可指定 `"driver": "xcuitest"`，直接通过 XCUITest 观察前台应用及操作控件。省略该字段时，默认先尝试进程内桥接，在需要时回退到 XCUITest。检查实际用户可见的结果，每项 UI 条件最多等待 15 秒。确认内容可被导出后，可在自定义 JSON 顶层设置 `"allowScreenshot": true` 并使用 `--export` 导出。

对 UIKit 增加 `{"expect":{"hittable":"bookmarkButton"}}` 来验证 `UIControl` 中心由控件自身命中，或增加 `{"expect":{"notTruncated":"pageTitle"}}` 来验证标准单行 `UILabel` 的文本宽度。将标识设在控件或标签本身。这些检查会在 `auto` 下选用进程内桥接执行整份场景。显式 `xcuitest` 支持按 XCUITest 命中点判断的 `hittable`，`notTruncated` 需要进程内桥接。检查不会激活控件。标题必须缩放字体才能尝试容纳时，结果为无法判定。CLI JSON 和 `apploop_run_report` 在断言的 `details` 返回原因和可用的宽度数值。

## 退出和崩溃

- 先看 `failure.step`、`failure.code`、`cleanup`。`APP_CRASHED` 与 `APP_EXITED` 都使用退出码 4。`crash.symbolication` 为 `matched` 时，`frames` 才能用作本次构建的源码位置。先从首个应用栈帧开始排查。不要在共享报告中复制原始系统诊断。
- 进程仍在、断言不通过时先核对界面、请求和输入。点击命令被接受，仍要确认目标状态发生变化。
- 内置的 `@sample` 始终运行随包提供的源码。验证自己修改的工程时，用项目相对路径、明确的 scheme 和独立的场景名，确认 `inputs.sample` 为 `false` 并比对 `inputs.sourceDigest`。这两个字段适用于扫码场景。

## 扫码演示与专项检查

只有用户要求演示时运行随包分发的 ScanLogin 场景：

- `scan-login` 验证 HTTP 500 后显示重试并结束加载。用 `--variant buggy` 复现持续加载，使用 `--variant fixed` 比较同一断言。
- `scan-success` 验证 HTTP 200 登录成功。
- `scan-blank` 验证空白模拟输入不会触发登录请求。

`offline-check` 检查入口能力，无需启动模拟器。

针对已经使用 AppLoop 模拟相机与本地登录服务的用户应用，可在项目的 `.apploop/scenarios/<name>.json` 定义扫码场景。格式参考随包分发的 `runtime/examples/scan-login/scenarios/`。设置真实项目的相对路径和 scheme，按序检查点击、相机播放、本地请求数和 UI 结果。

自定义扫码场景需要应用使用 `AVCaptureVideoDataOutput` 接收并解码模拟画面，并向 `APPLOOP_LOGIN_URL` 提供的本机地址发送 POST，JSON 请求体为 `{"code":"<解码文本>"}`。示例场景使用 `scanButton`、`loadingIndicator`、`retryButton` 和 `loggedIn`；自定义场景应填写项目控件实际暴露的 accessibility identifier。缺少这些集成时，为用户项目配置适合的检查或报告阻塞。

## 输入、滑动和持久化

- 输入可用 `{"typeText":{"target":"field","text":"Sample 42"}}`，滑动可用 `{"swipe":{"target":"list","direction":"up"}}`。只用合成文本，禁用含私密值的截图。两者使用 XCUITest。操作后追加用户可观察的 UI 断言。
- 对持久化场景，在写入进度与读取结果之间添加 `{"coldRestart":true}`。检查旧进程确已退出、新进程不同、数据容器相同，以及原值在重启后仍可见。
- 可用 `{"testEndpoint":"offline"}` 和 `{"testEndpoint":"online"}` 成对包围操作。只对 Debug 应用通过 `APPLOOP_TEST_ENDPOINT` 接入的本地 GET 服务有效。进程内 TCP 观测不代表系统全局离线。务必另查业务层失败及恢复。
- 重启和端点验证使用默认进程内驱动。与输入、滑动、显式 XCUITest 分开运行。
