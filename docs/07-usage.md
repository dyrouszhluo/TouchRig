# 使用指南

本页说明 iOS 工程接入。参见[画布与输入](09-p2.md)、[Android](android.md)、[跨端场景](journey.md)、[MCP 分组](mcp-profiles.md)与[当前验收记录](12-acceptance.md)。

## 项目检查

将 `APPLOOP` 设为技能目录下 `scripts/apploop` 的绝对路径，`PROJECT` 设为项目根目录。源码中也可用 `bin/apploop`。下面的命令均为 CLI 调用，Agent 和 CI 可以使用相同入口。

```sh
"$APPLOOP" --project "$PROJECT" doctor --json
"$APPLOOP" --project "$PROJECT" scenario list --json
"$APPLOOP" --project "$PROJECT" build --path Demo.xcodeproj --scheme Demo --json
"$APPLOOP" --project "$PROJECT" scenario run ios-smoke --json
```

自动发现要求唯一项目和 scheme。多个目标或需要检查交互时，创建 `$PROJECT/.apploop/smoke/login-smoke.json`：

```json
{
  "version": 1,
  "app": {"path": "Demo.xcodeproj", "scheme": "Demo"},
  "driver": "xcuitest",
  "steps": [
    {"expect": {"visible": "loginButton"}},
    {"tap": "loginButton"},
    {"expect": {"absent": "loginButton"}}
  ]
}
```

```sh
"$APPLOOP" --project "$PROJECT" scenario run login-smoke --export ./smoke-results --json
```

替换为应用中的 accessibility identifier。省略 `driver` 时先尝试进程内桥接，必要时回退 XCUITest；显式指定 `xcuitest` 可直接使用它。每步最多点击一次，条件等待窗口为 15 秒，首次构建和连接另需时间。仅在确认画面可导出后设置顶层 `allowScreenshot: true`。

## 扫码演示与修复

仅在需要演示时运行内置场景。使用技能目录内的运行时示例，不需要用户项目：

```sh
SAMPLE="/absolute/path/to/apploop/runtime/examples/scan-login"
"$APPLOOP" --project "$SAMPLE" scenario run scan-login --variant buggy --json
"$APPLOOP" --project "$SAMPLE" scenario run scan-login --variant fixed --json
"$APPLOOP" --project "$SAMPLE" scenario run scan-success --json
"$APPLOOP" --project "$SAMPLE" scenario run scan-blank --json
```

`scan-login` 模拟 HTTP 500，检查重试提示及加载结束。修复前后保持同一断言，记录失败报告中的步骤和时间线。对实际项目，扫码场景需要应用接入相应模拟输入与本地服务；格式参见示例的 `scenarios/`。可关联一次修复后的重跑：

```sh
"$APPLOOP" --project "$PROJECT" scenario run "$SCENARIO" \
  --request-id "$(uuidgen)" --parent-run "$FAILED_RUN_ID" --json
```

## 异步运行与 CI

```sh
"$APPLOOP" --project "$PROJECT" scenario run login-smoke --request-id "$(uuidgen)" --async --json
"$APPLOOP" --project "$PROJECT" run status "$RUN_ID" --json
"$APPLOOP" --project "$PROJECT" run cancel "$RUN_ID" --request-id "$(uuidgen)" --json
"$APPLOOP" --project "$PROJECT" run report "$RUN_ID" --json
```

从提交结果读取 `runId`，按需取消；轮询状态至完成后读取报告。同步运行可直接导出：

```sh
"$APPLOOP" --project "$PROJECT" scenario run login-smoke \
  --request-id "$(uuidgen)" --junit ./artifacts/junit.xml \
  --export ./artifacts/run --json
```

CI 根据退出码处理结果：0 通过（异步时为已受理），1 断言失败，2 参数或配置错误，3 环境缺失，4 执行或清理失败，5 已取消。仓库内的 [CI 示例](../ci/README.md) 提供批量脚本。导出前检查产物是否包含敏感信息。

## MCP

在宿主的 MCP 配置中注册 stdio 服务，替换绝对路径。以下为常见的配置形式：

```json
{
  "mcpServers": {
    "apploop": {
      "command": "/absolute/path/to/apploop/scripts/apploop",
      "args": ["mcp", "serve", "--project", "/absolute/path/to/project"]
    }
  }
}
```

服务提供 doctor、describe、独立构建（`apploop_build`）、场景列表与提交、状态、报告、取消和产物读取工具。工具名及参数见技能目录的 `references/cli-ci-mcp.md`。宿主配置格式可能不同；仅将服务接入获授权的项目。
