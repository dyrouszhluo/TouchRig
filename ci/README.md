# AppLoop 本地 CI 示例

`ci/check.sh` 提供无云端上传、无外部依赖的本地 CI 检查脚本，调用 `bin/apploop` 执行 `doctor` 和场景校验，并为每个场景输出 JSON 报告、JUnit XML 以及导出产物。

## 用法

```bash
# 默认输出到 ./ci-out，依次在随附示例上运行 scan-login、scan-success、scan-blank
./ci/check.sh

# 指定输出目录
./ci/check.sh /tmp/apploop-ci-out

# 仅运行轻量级离线入口检查（不启动模拟器）
./ci/check.sh /tmp/apploop-ci-out offline-check

# 指定项目时，默认执行该项目的 ios-smoke
./ci/check.sh --project /path/to/project /tmp/apploop-project-out

# 指定变体和项目自有场景
./ci/check.sh --project /path/to/project --variant buggy /tmp/apploop-custom-out login-smoke
```

每次运行请选择一个新目录或现有的空目录作为 `OUTPUT_DIR`。脚本会拒绝含有旧文件的目录及目录符号链接。每个场景名只能使用小写 ASCII 字母、数字、下划线和连字符，以字母或数字开头，最多 64 个字符。同一次运行中的场景名必须唯一。

使用 `--project` 或 `APPLOOP_PROJECT` 指定项目后，只有随附的 `examples/scan-login` 项目可直接选用内置扫码场景。其他项目若指定 `scan-login`、`scan-success` 或 `scan-blank`，须在 `.apploop/scenarios/` 下提供对应 JSON 并选择项目自己的 App。项目自定义场景选择 `@sample` 时，该场景以配置错误结束。

## 输出结构

```text
<OUTPUT_DIR>/
├── doctor.json
└── <scenario>/
    ├── report.json
    ├── junit.xml
    └── export/
```

## 退出码

脚本会保留 `bin/apploop` 的非零退出码（即使场景失败，也会继续完成其余场景并输出对应报告后再返回首个非零退出码）：

- `0`：全部通过
- `1`：断言失败
- `2`：配置或参数错误
- `3`：环境能力缺失
- `4`：执行或清理失败
- `5`：已取消

## P2 输入会话检查（显式运行）

此检查独立于 `check.sh`，需要 macOS、Python 3、完整 Xcode（含 `xcrun`、Swift 编译器和 iOS Simulator runtime），以及运行模拟器和构建 Input Lab 的权限。使用两个专用模拟器验证合成摄像头、合成麦克风和 PencilKit；会创建本地会话并在结束时请求清理。

```sh
./ci/check-inputs.sh
# 将 JSON 保存到新的文件；进程退出码仍表示检查结果
./ci/check-inputs.sh > /tmp/apploop-inputs-result.json
```

便携技能包中执行 `"$RUNTIME/ci/check-inputs.sh"`，其中 `RUNTIME` 为技能目录下的 `runtime` 绝对路径。脚本不接受参数。检查结果以 JSON 写入标准输出，成功退出 `0`，检查失败退出非零；参数错误退出 `2`。构建工具可能需要较长时间。重定向时选择可写的新文件，避免覆盖已有报告。

## 双端场景与主机回归

`tools/check-host.sh` 运行无设备回归。`ci/check-mobile.sh --project "$PWD" --avd "$AVD" --output-dir ci-out/mobile` 使用临时 iOS 和 Android 目标，运行内置登录故障与恢复流程，写出 JSON 和 JUnit。已有授权目标可按[场景接口](../docs/journey.md)使用 `ci/check-journey.sh`。所有目标都应显式确认重置与回收。

[双端 CI 配置](../docs/mobile-ci.md) · [分层验证手册](../docs/verification.md) · [Mac Runner 注册与取消](../docs/mac-runner.md)

## 生产候选验证

在已配置生产 profile 的发布主机上，从已审核提交的干净检出运行 `./ci/check-candidate.sh "$PROJECT" "$PROFILE"`。命令将 JSON 写到标准输出，并透传验证退出码。候选须通过场景、旅程、真机及 Release 启动检查。管理员策略可要求 Mac Runner 对同一提交独立执行固定场景。证据缺失、失败或过期时，签名阶段保持阻塞。CI 入口只运行计划与验证。 [候选策略](../docs/store-adapters.md#candidate-verifier-policy)
