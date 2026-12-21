# P08 · Control v1 控制接口与兼容样例

本目录包含 `docs/tasks/P08.md` 的独立实现、样例、测试与最小客户端，零第三方依赖（仅 Python 3 标准库与 POSIX `sh`）。

## 目录结构

- `control_v1.py`: 内存任务表（`InMemoryControlEngine`）、假时钟（`FakeClock`）、共用操作目录（`CATALOG`）与结构化错误（`ControlError`），实现 Control v1 全部六项接口：`describe`、`submit`、`status`、`cancel`、`report`、`artifact`。
- `cli.py`: 最小 CLI 入口，直接调用 `InMemoryControlEngine`（不包裹 MCP），按 `docs/02-contracts.md` 约定返回退出码（0 通过/受理、1 断言失败、2 配置/冲突错误、5 取消）。
- `mcp_server.py`: 最小 MCP stdio JSON-RPC 2.0 服务端，直接调用 `InMemoryControlEngine`（不包裹 CLI），`stdout` 仅承载协议，`stderr` 输出诊断。
- `clients/shell_client.sh`: 最小 shell 测试客户端。
- `clients/mcp_client.py`: 最小 MCP stdio 测试客户端。
- `samples/control-requests.json`: CLI 与 MCP 对照请求样例。
- `test_control.py`: 单元测试与 CLI/MCP 等价性集成测试。

## 可复现命令

```sh
python3 labs/control/test_control.py
```

单独运行最小客户端：

```sh
sh labs/control/clients/shell_client.sh
python3 labs/control/clients/mcp_client.py
```

## 环境版本

- OS: macOS (arm64)
- Python: 3.9.6（仅标准库，无外部依赖）
- Shell: POSIX `sh`

## 预期与实测差异

- 预期：CLI 与 MCP 共享同一操作目录与核心引擎，输出等价；重复 `requestId` 幂等返回原 `runId` 且不重复执行；参数冲突返回 `REQUEST_ID_CONFLICT`；取消后 `status`/`report`/`artifact` 仍可恢复查询。
- 实测：4 项自动化测试全部通过，无预期偏差。

## 脱敏证据

样例产物 `frame-stats` 与 `http-login` 中的敏感字段（`token`、`auth`）均以 `[REDACTED]` 脱敏输出，支持按 `offset`/`limit` 分片读取。

## 未覆盖项与局限

- 仅使用内存任务表与假时钟替身，未接入真实模拟器、Xcode 构建、文件持久化锁或并发多进程写冲突控制。
- 未覆盖真实宿主（Claude Code / Codex 等）MCP 注册安装器与 Skill 触发测试（留待 A01-A04 及 G03 联调）。
- 替身通过仅代表 P08 独立协议验证通过。
