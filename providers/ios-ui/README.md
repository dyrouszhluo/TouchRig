# iOS UI Bridge (`providers/ios-ui`)

用于 AppLoop 自有 iOS 模拟器测试 App 的显式注入动态库（`DYLD_INSERT_LIBRARIES`）。仅在测试启动时加载，通过主线程公开的 UIKit 与 SwiftUI Accessibility API 提供安全快照与点击能力，不依赖私有权限、不包含任意脚本或宿主机不安全操作。

## 构建

```sh
providers/ios-ui/build.sh /abs/path/to/libAppLoopUIBridge.dylib
```

## 文件协议

应用沙盒 `Documents/` 目录下：

- 请求：`Documents/apploop-ui.in`（必须原子覆盖写入，每次请求使用新的唯一 `id`）
  ```json
  {"id": "req-1", "action": "snapshot"}
  {"id": "req-2", "action": "tap", "target": "scanButton"}
  ```
- 响应：`Documents/apploop-ui.out`（动态库原子写入）
  ```json
  {"id": "req-2", "ok": true, "visible": ["loadingIndicator"], "error": null}
  ```

仅支持 `snapshot` 与 `tap` 两种动作。

## 实时预览

启用 `allowPreview` 的会话可按请求获取应用画面。Worker 在每次请求前检查会话状态和模拟器归属，再向本会话的应用专用连接发送取帧指令。应用只在前台活跃时通过 UIKit 在主线程渲染当前场景中的主内容窗口，优先选取关键窗口。独立的系统界面、其他应用和其他场景不在捕获范围内。画面保持宽高比，最长可达 1200 像素宽、850 像素高，JPEG 上限为 2 MiB。

每个会话使用独立的 `127.0.0.1` 临时端口及双向验证凭据，由 `SIMCTL_CHILD_APPLOOP_PREVIEW_PORT` 和 `SIMCTL_CHILD_APPLOOP_PREVIEW_TOKEN` 传给目标应用。应用启动时建立连接，收到通过验证的取帧请求后才渲染。JPEG 仅通过内存和回环连接传输。预览不使用命令文件、截图文件、摄像头或麦克风。

## Python 侧调用示例

```python
import json
import os
import time
import uuid
from pathlib import Path


def send_ui_command(
    documents_dir: Path,
    action: str,
    target: str | None = None,
    timeout: float = 5.0,
) -> dict:
    req_id = uuid.uuid4().hex
    payload = {"id": req_id, "action": action}
    if target is not None:
        payload["target"] = target

    in_path = documents_dir / "apploop-ui.in"
    out_path = documents_dir / "apploop-ui.out"
    tmp_path = documents_dir / f".apploop-ui.in.{req_id}.tmp"

    tmp_path.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp_path, in_path)

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if out_path.exists():
            try:
                resp = json.loads(out_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                time.sleep(0.02)
                continue
            if resp.get("id") == req_id:
                return resp
        time.sleep(0.05)

    raise TimeoutError(f"UI bridge timeout for action={action!r} id={req_id}")


# 示例：
# snap = send_ui_command(docs, "snapshot")
# assert "scanButton" in snap["visible"]
# res = send_ui_command(docs, "tap", target="scanButton")
# assert res["ok"] is True
```
