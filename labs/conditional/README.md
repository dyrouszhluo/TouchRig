# P02 · 编译条件诊断 (`labs/conditional/`)

遵循 [docs/tasks/P02.md](../../docs/tasks/P02.md) 与 Build v1 边界（工程快照与目标 → 产物引用、平台、架构、诊断；构建不启动设备）。

## 目录结构

- `conditional_diag.py`：Build v1 实现（Swift `#if targetEnvironment(simulator)` 与 Objective-C `TARGET_OS_SIMULATOR` 源码扫描、隔离 `AppLoopDebug` 构建、`lipo`/`otool`/`nm` 二进制检查与失败层判定）。
- `fixtures/compiled_out/`：微型工程 A（标准模拟器构建中 `apploop_target_start_capture` 被条件编译裁剪，含 Swift 与 Obj-C 守卫；隔离 `AppLoopDebug` 通过 `-D APPLOOP_SIMULATOR_BRIDGE` 恢复调用）。
- `fixtures/runtime_no_device/`：微型工程 B（模拟器构建保留 `apploop_target_start_capture`，运行时因模拟器无实体采集设备返回 `runtimeNoDevice`）。
- `tests/test_conditional_diag.py`：独立单元测试（零外部依赖）。

## 可复现命令

```bash
python3 -m unittest discover -s labs/conditional/tests -v
```

单次 CLI 诊断示例：

```bash
python3 labs/conditional/conditional_diag.py \
  --project labs/conditional/fixtures/compiled_out \
  --configuration Debug \
  --sdk iphonesimulator \
  --arch arm64
```

## 环境版本

- macOS `arm64`
- Xcode `27.3` (`27C47`), iPhoneSimulator27.3.sdk & iPhoneOS27.3.sdk
- Apple Swift `6.4.4` (`swiftlang-6.4.4.3.6`, `clang-2100.5.3.3`)
- Python `3.9.6`（仅使用标准库 + Xcode 工具链）

## 预期与实测差异

| 检查项 | 预期 | 实测 | 结论 |
|---|---|---|---|
| `compiled_out` (`Debug`, `iphonesimulator`) | `failureLayer = build-time-compiled-out`，检出 Swift & Obj-C 守卫，无探针符号 | 一致（检出 `CaptureService.swift:10` 与 `LegacyBridge.m:4`） | 通过 |
| `compiled_out` (`AppLoopDebug`, `iphonesimulator`) | 隔离构建恢复 `apploop_target_start_capture`，含 `apploop_probe_capture_restored` | 一致，`isolated = true` | 通过 |
| `compiled_out` (`Release`, `iphonesimulator` / `iphoneos`) | 标准 Release 不含探针符号；`iphoneos` 含目标符号且 `binaryPlatform = IOS` | 一致，`probeSymbolsPresent = []` | 通过 |
| `runtime_no_device` (`Debug`, `iphonesimulator`) | `failureLayer = runtime-no-device`，保留目标符号，无源码守卫，无探针 | 一致 | 通过 |
| `otool -l` 平台字段 | 文本平台名 | 本机工具链输出数字枚举（`2` = `IOS`，`7` = `IOSSIMULATOR`） | 已在解析层映射并覆盖测试 |
| 模块缓存隔离 | 不污染宿主缓存 | 使用独立 `-module-cache-path` / `-fmodules-cache-path` | 通过 |

## 脱敏证据

`python3 -m unittest discover -s labs/conditional/tests -v` 实测结果：

```text
test_compiled_out_debug_identifies_build_time_layer ... ok
test_compiled_out_isolated_apploop_debug_restores_call ... ok
test_runtime_no_device_distinguished_from_compile_stripping ... ok
test_standard_release_contains_no_probe_symbols ... ok

Ran 4 tests in 19.147s
OK
```

## 未覆盖项与局限

- 未解析 `.xcodeproj`/`project.pbxproj` 的 `EXCLUDED_SOURCE_FILE_NAMES` 或 SwiftPM `Package.swift` 条件目标；当前使用最小 `project.json` 快照描述。
- 未包含预编译真机 `.xcframework` 缺 simulator slice 的自动检测样例。
- 未启动模拟器进程实际执行二进制（按 Build v1 边界，构建诊断不依赖设备启动；运行时行为验证由 P01/P04 覆盖）。
