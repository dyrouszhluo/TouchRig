# MCP 集成验证

需要 Python 和官方 `mcp` 包（验证版本：1.30.0）。在仓库根目录运行：

```sh
python3 -m pip install 'mcp==1.30.0'
python3 integration/p1/verify_mcp.py --apploop "$PWD/bin/apploop" --project "$PWD"
```

默认运行无需模拟器的 `offline-check`。脚本检查 CLI 与 MCP 结果一致、请求重放与冲突、证据分块读取及路径拒绝。可用 `--scenario` 指定场景。成功时输出 PASS；失败时以非零状态退出。
