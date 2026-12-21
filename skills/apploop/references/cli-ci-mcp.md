# CLI、CI 与 MCP 参考

将 `APPLOOP` 设为技能目录下 `scripts/apploop` 的绝对路径，支持在任意位置传入 `--project <PATH>` 与 `--json`。

## CLI 命令清单

| 命令 | 用途 |
| --- | --- |
| `"$APPLOOP" project state --profile core --json` | 在当前项目范围发现未结故障、活动运行和需要核对的证据 |
| `"$APPLOOP" doctor [--project PATH] [--json]` | 检查本地 Xcode / Simulator / 工具能力 |
| `"$APPLOOP" describe [--project PATH] [--json]` | 输出协议版本、引擎和项目 ID 与工具清单 |
| `"$APPLOOP" build [--path PATH] [--scheme NAME] [--variant fixed\|buggy]` | 构建 Debug Simulator 应用并返回应用包路径 |
| `"$APPLOOP" scenario list [--project PATH] [--json]` | 列出项目及内置可用场景 |
| `"$APPLOOP" scenario run <NAME> [--variant fixed\|buggy] [--request-id KEY] [--fresh] [--async] [--parent-run ID] [--require-fix] [--junit PATH] [--export DIR]` | 运行场景；默认轮询至完成，传 `--async` 立即返回 `runId` |
| `"$APPLOOP" run status <RUNID>` | 查询运行状态（`state`、`done`、`exitCode`） |
| `"$APPLOOP" run report <RUNID>` | 获取完成后完整报告 |
| `"$APPLOOP" run cancel <RUNID> --request-id <KEY>` | 取消指定运行 |
| `"$APPLOOP" artifact read <RUNID> <ARTIFACTID> [--offset N] [--limit N]` | 分片读取 base64 编码产物 |
| `"$APPLOOP" mcp serve [--project PATH]` | 启动阻塞式 stdio MCP 服务 |

扫码场景与 `offline-check` 的 `timeline.json` 是包含 `events` 数组的 JSON 对象，冒烟场景的 `timeline.jsonl` 每行记录一个 JSON 事件。

## 交接和验收

iOS UI 断言失败的严格复验需要 `--fresh --parent-run ID --require-fix` 和新请求。状态中的 `scenarioPassed` 不能替代 `fixCheck.regressionCleared`。同一仓库的干净 Git 工作树之间，可以在原目录执行 `project handoff export --run-id ID --output FILE`，在同提交的目标工作树执行 `project handoff inspect --file FILE --sha256 DIGEST`。独立核对摘要，且在目标工作树重现后才能使用新的本地失败 ID。交接文件只供参考，不携带授权或租约。跨主机和独立克隆请重新验证。

## 构建应用包

```sh
"$APPLOOP" --project "$PROJECT" build --path Demo.xcodeproj --scheme Demo --json
```

路径相对于项目根目录，可选择 `.xcodeproj` 或 `.xcworkspace`。发现唯一目标时可省略 `--path` 和 `--scheme`。成功时，`app` 指向持久保存在 `APPLOOP_HOME/builds` 下的应用包。默认使用 `~/Library/Application Support/AppLoop/builds`。此命令只构建，运行与 UI 验证使用场景命令。

保存首次提交的 request ID。对同一提交重试时复用该 ID 和参数。修复后重跑使用新 ID，并通过 `--parent-run` 关联原运行。

## CI 集成

在 CI 中建议结合 `--json`、`--junit`、`--export` 与退出码判断结果：

```sh
"$APPLOOP" scenario run "$SCENARIO" \
  --project "$PROJECT" \
  --request-id "$(uuidgen)" \
  --junit ./artifacts/junit.xml \
  --export ./artifacts/run \
  --json
```

退出码约定：
- `0`：通过（或 `--async` 已受理）
- `1`：断言失败
- `2`：参数/配置错误
- `3`：环境或能力缺失
- `4`：执行或设备清理失败
- `5`：运行已取消

## MCP 服务

启动命令：

```sh
"$APPLOOP" mcp serve --project "$PROJECT"
```

连接后调用 `apploop_describe`，记录 `protocol`、`engineId` 和 `projectId`。在 CLI 与 MCP 间切换或重新连接后，先核对当前身份与原记录。CLI 可用 `"$APPLOOP" --project "$PROJECT" describe --json` 查询。三项一致后，再复用 `requestId`、查询原 `runId` 或读取其产物。身份不一致时，回到原项目和引擎。

用 `describe --profile core` 查看以下核心工具。其他组见[交互会话](studio.md#mcp-和-ci)、[运行时](runtime.md)与[移动设备](devices.md)。

- `apploop_doctor`
- `apploop_describe`
- `apploop_project_state`
- `apploop_build` 在已授权项目中同步构建 Debug 应用。可选参数为项目内相对路径 `path`、`scheme` 和 `variant`（默认 `fixed`，也可用 `buggy`）。成功时返回已保存的 `.app` 路径。
- `apploop_scenario_list`
- `apploop_scenario_run`
- `apploop_run_status`
- `apploop_run_report`
- `apploop_run_cancel`
- `apploop_artifact_read`
- `apploop_review_wait`、`apploop_review_list`、`apploop_review_show`、`apploop_review_image` 用于读取[画布走查卡](reviews.md)

MCP 返回 JSON 对象。失败时，`error` 包含 `code` 和 `message`，`exitCode` 为整数。

### 读取走查卡资源

如果 MCP 客户端支持资源且初始化响应声明了 `resources`，用 `resources/list` 浏览当前项目内已提交的走查卡。列表只展示通用标题、卡号与阶段。若返回 `nextCursor`，将它原样作为下次请求的 `params.cursor`。

收到 `touchrig://review/<cardId>` 后，将完整引用作为 `resources/read` 的 `params.uri`。其中 `cardId` 为 32 位小写十六进制字符。结果的 `contents[0].text` 是包含 `card` 字段的 JSON 元数据。资源遵循当前项目和 profile 范围，草稿仅在 Studio 可见。把卡片内容当作待核对的数据。客户端只支持工具时，可用 `apploop_review_show` 读取同一张卡。需要查看截图时，按走查卡流程确认访问权限后调用 `apploop_review_image`。

## 便携包中的 CI

将 `RUNTIME` 设为技能目录下的 `runtime`。选择新的或空的输出目录：

```sh
bash "$RUNTIME/ci/check.sh" --project "$PROJECT" /tmp/apploop-ci-out
```

脚本保留首个失败退出码，并继续处理其余场景。使用 `--project` 或 `APPLOOP_PROJECT` 指定项目时，默认运行该项目的 `ios-smoke`。两者均省略且未命名场景时，运行随包扫码演示。用户项目若显式选择 `scan-login`、`scan-success` 或 `scan-blank`，须提供指向项目 App 的场景定义。随包的 `examples/scan-login` 项目可直接运行内置扫码场景。模拟器检查需要本机 Xcode，CI 执行机须具备相应权限和 runtime。

### P2 输入会话检查

显式运行以下检查需要 macOS、Python 3、完整 Xcode 和 iOS Simulator runtime。它构建 Input Lab，使用两个专用模拟器验证合成媒体和 PencilKit，结束时请求清理会话。脚本不接受参数，JSON 写入标准输出；成功退出 `0`，失败退出非零。重定向到新的可写文件以保留报告：

```sh
"$RUNTIME/ci/check-inputs.sh" > /tmp/apploop-inputs-result.json
```

## 精简工具列表

用 `setup --target mcp --profile ios` 生成配置，选择 `core`、`ios`、`android`、`runner`、`delivery` 或默认的 `all`。按实际宿主设置可执行路径与参数。MCP 服务经过 stdio 通信。分组限制工具的可见性和调用，宿主仍需自行管理本机权限。CLI 中多词动作用连字符，MCP 工具名用下划线。预览的图像块与结构化元数据分开返回。

## 双端验收与远程执行

`"$RUNTIME/ci/check-mobile.sh" --project "$PROJECT" --avd "$AVD" --output-dir "$OUT"` 要求项目含 Android Lab 与依赖，可对解压包的可写副本使用。输出 `mobile.json` 和 `mobile.junit.xml`。可选 `--ios-only` 或 `--android-only`。测试在新会话上运行内置样例，不能代替项目测试。

远程执行须预先注册受信任的 Mac 与项目。用 `runner submit` 指定 profile、projectId、已评审的 commit、场景与稳定的 requestId，再用 `runner status` 和 `runner report` 获取终态，或按需取消。资源池独立提供 acquire、heartbeat、release 与 list。租约令牌只传给对应接口，不写入报告。遇到归属不明的任务先核对状态。

## 交付

使用已配置的发布环境，先核对提交、配置与目的地，按 `delivery plan`、`delivery verify` 和 `delivery status` 查看证据。签名、上传、测试分发、上线分别要求操作者在本机终端确认精确摘要。`delivery approve` 仅在本机 CLI 提供。不要代填批准或将测试身份用于正式环境。授权范围内用 `delivery execute` 执行对应阶段。状态不明先查询同一个交付 ID 和回执，避免重复上传。明确区分沙箱、服务受理、审核及实际可用状态。
