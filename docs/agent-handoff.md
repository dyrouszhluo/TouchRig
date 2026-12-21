# 在 Agent 之间交接一次 iOS 修复

AppLoop 在同一台 Mac 上记录场景执行。更换宿主或清空聊天历史后，把它指向原项目路径和同一个 `APPLOOP_HOME`。仓库代码、构建脚本和目标模拟器需要受信任。CLI 与 MCP 通过相同引擎验证证据。

## 找到真正未解决的问题

```sh
bin/apploop --project "$PROJECT" --json project state --profile core
bin/apploop --project "$PROJECT" --json run report "$FAILED_RUN_ID"
```

如有 `reviewInbox`，从[原始走查卡](../skills/apploop/references/reviews.md)确认预期并认领。用 `review baseline` 绑定原始失败后再修改代码。

从 `open` 选择失败的 `runId`。用 `failure.step` 定位场景文件中的动作，编号从 1 开始。断言里还包括第 0 步的前台检查，所以 `failure.assertionIndex` 可能比步骤号大 1。查看 `recent` 中与该次失败关联的复验。`scenarioPassed` 只说明当次场景通过。

例如，执行「下一课」后应看到指定的第二课。如果把目标改成每课都有的题目区域，两个测试可能都报告 `step 11 visible`。引擎会根据实际目标给出不同的 `specDigest`，保留原失败并返回 `SPEC_CHANGED`。业务要求确实需要变更时，请单独评审新条件，在受控策略中更新基线，并记录旧要求的处置。

`apploop_project_state` 的 MCP 参数为 `{}`。可见内容取决于服务端 profile。`core` 可查询工作区概要、运行和已提交的走查卡，`ios` 还可查看会话，`runner` 只列本地登记的作业引用，`delivery` 列阶段和待核对的操作。观察本地路由无法证明远程作业仍在运行，因此状态为 `unknown`。`reconcile` 只说明有待核对的分发记录。不要为了刷新状态而调用 `delivery_execute`。

- `scope` 区分 `tool_only`、`sample` 和 `project`。`readiness.develop` 只做静态探测。多目标需要选择，设备就绪仍须单独检查。空目录跑通 `offline-check` 不能算 App 通过。
- `active`、`open`、`recent` 和各可见来源的列表最多分别展示 20 条。每个来源检查至多 256 个目录项，读取所有状态文件的预算为 8 MiB，单文件最多 1 MiB。`truncated: true` 或 `blockers` 非空时不可据此断言没有其他未结事项。
- 查询不会创建运行、恢复工作进程、申请租约、启动设备或联系商店。`nextAction` 是建议，任何执行操作都会重新验证权限。`unverified` 说明当前工具尚无相应证据，例如独立脚本的 Release 验收需要另附报告。

## 验证代码修复

从 `.apploop/smoke/` 读取原条件。修复业务代码后在相同环境中使用新的请求 ID。

```sh
bin/apploop --project "$PROJECT" --json scenario run "$SCENARIO" \
  --parent-run "$FAILED_RUN_ID" --fresh --request-id "$(uuidgen)" \
  --require-fix --junit "$RESULTS/retest.xml"
```

`--require-fix` 用于同步 CLI 和 CI，必须同时给出 `--parent-run` 和 `--fresh`。当测试本身通过但不能确认修复，命令返回 1，`scenarioExitCode` 保留 0，JUnit 追加一项失败。没有使用该开关时仍返回场景本身的退出码。CLI 导出与 MCP 按 ID 查询的区别是前者还知道这次提交是否重放。

MCP 调用 `apploop_scenario_run` 时指定 `scenario`、新 `requestId`、`parentRun` 和 `fresh: true`。先检查提交响应 `replayed: false`，再通过 `apploop_run_status` 查询终态并读 `apploop_run_report`。同参数重发同一请求将复用原运行，即使指定了 `fresh`。按 ID 查询的历史报告保持不变。提交响应若为 `replayed: true`，不能把历史通过计作新验证。

| 判断 | 下一步 |
| --- | --- |
| `REGRESSION_CLEARED` | 原 UI 条件在新的构建中通过。继续回归并收集独立发布证据。 |
| `SPEC_CHANGED` 或 `SCENARIO_CHANGED` | 核对原场景、动作、目标、驱动策略和验收版本。 |
| `REPLAYED`、`PARENT_NOT_COMPLETE` 或 `INVALID_IDENTITY` | 等原失败终结，确保使用同一变体和新请求。 |
| `ENV_CHANGED` 或 `EXECUTION_CHANGED` | 核对模拟器、SDK、数据起点和实际驱动。 |
| `RERUN_PASSED` 或 `APP_UNCHANGED` | 确认源码和实际编译产物都体现了修复。排查偶发失败。 |
| `INVALID_BASELINE`、`INVALID_CURRENT`、`INVALID_PROVENANCE` 或 `INCOMPLETE_EVIDENCE` | 检查原始失败类型、构建和回收状态。历史数据缺字段时重新复现。 |

自动判定当前覆盖 **Debug iOS Simulator 的 UI 断言失败**。要求失败先完成、场景一致、执行前缀可比、新执行包含全部必测动作，并且新旧运行都回收完成。构建失败时可读 `buildLocations` 的项目内文件名和行号。进程退出和崩溃按[故障诊断](13-diagnostics.md)处理，不能把一次无崩溃就写成根因已证实。

### 指纹的范围

`acceptance` 由解析后的应用路径、scheme、有序动作与目标、断言总数和驱动回退规则生成。控制台显示名称、缩进和是否截图不参与判定。`assertionId` 由规格摘要和步骤号派生，实际驱动单独逐步核对。独立管理员策略负责把审核过的摘要固定在被测分支之外，见[验证器迁移](store-adapters.md#verifier-policy)。

`provenance` 对比构建前后的 iOS 源文件和工程配置，独立记录安装前 App 包、系统运行时、机型、SDK、架构和空容器起点。源码摘要只覆盖 `apploop/provenance.py` 列出的代码、布局和工程文件，排除隐藏目录、验证脚本目录、缓存和外部依赖。仅修改资源或服务端的修复需要另外验收。超过 50,000 个目录项、1 GiB、遇到不可可靠读取的链接或编译中源码变化时保持未验证。这些字段不认证签名版本，也无法独立证明远程服务或硬件行为。

## 跨 Git 工作树交接

仅限同一台 Mac、同一 Git 公共目录、相同干净提交的两个受信工作树。显式导出未结的自定义 UI 场景失败。用受信渠道单独传递导出结果中的摘要，接收者核对后必须在自己的工作树重新复现。

```sh
bin/apploop --project "$SOURCE" --json project handoff export \
  --run-id "$FAILED_RUN_ID" --output "$TRANSFER_FILE"
bin/apploop --project "$DESTINATION" --json project handoff inspect \
  --file "$TRANSFER_FILE" --sha256 "$TRUSTED_SHA256"
```

文件须放在项目外的全新路径。内容只包括仓库和快照标识、来源运行引用、场景、步骤与相关摘要。`inspect` 不会导入历史运行，不能把外来引用用于本地 `--parent-run`。独立克隆、其他主机、工作区有改动、目标不一致或文件被替换时均拒绝。审批、设备租约、原始日志和凭据不会随文件转移。CLI 专用的文件操作不向 MCP 暴露任意读写路径。
