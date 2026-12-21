# MCP 集成验证

需要 Python 和官方 `mcp` 包（验证版本：1.30.0）。在仓库根目录运行：

```sh
python3 -m pip install 'mcp==1.30.0'
python3 integration/p1/verify_mcp.py --apploop "$PWD/bin/apploop" --project "$PWD"
```

默认运行无需模拟器的 `offline-check`。脚本检查 CLI 与 MCP 结果一致、请求重放与冲突、证据分块读取及路径拒绝。可用 `--scenario` 指定场景。成功时输出 PASS；失败时以非零状态退出。

## 输入与局部断网回归

在具备 Xcode 和 iOS 模拟器运行时的 Mac 上，从仓库根目录依次执行。每轮使用独立临时模拟器，无需接入外部服务。

~~~sh
bin/apploop --project integration/p1/InputProof --json scenario run input-proof --fresh
bin/apploop --project integration/p1/InputProof --json scenario run retry-proof --fresh
~~~

第一轮由 XCUITest 向文本框输入合成值并上滑，两个标识仅在应用实际收到对应事件时出现。第二轮使用进程内驱动。应用向 `APPLOOP_TEST_ENDPOINT` 发起 GET，确认连接失败才记录待重试状态。重启后重新读取，测试端点恢复后显式重试。只有收到 204 才清除待重试标志。再次冷启动检查标志确已清除。检查 `cleanup` 和每次端点切换的 `details.observations`。临时端点仅限回环地址，不应传入用户数据。
