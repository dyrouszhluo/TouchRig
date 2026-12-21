# P0.5 · Pencil 输入探针

```sh
P07_DEVICE_TYPE=iPad-Pro-11-inch-M5-16GB bash labs/pencil/run.sh "$(mktemp -d)/evidence"
```

从仓库根目录执行。需要 Xcode、iOS 27.3 模拟器 Runtime 与 Python 3.9+。省略 `P07_DEVICE_TYPE` 时依次测试 iPhone 18 Pro 和 iPad Pro 11 英寸 (M5)。每次只启动脚本自己创建的临时设备，采集后将其删除。输出包括模型对应的 `.jsonl` 原始记录、`-summary.json` 验证结果与 Xcode、SDK 和 Runtime 版本。

| 记录 | 证据 |
| --- | --- |
| `system.pencil`、`system.direct` | UIKit 的实际触摸回调。记录 `UITouch.type` 原值、坐标、阶段、压力、最大压力、仰角、方位角和系统 API 提供的滚转角。 |
| `system.pencil.hoverRecognizer` | 仅允许 Pencil 触摸的悬停识别器回调，记录悬停与移出、距离及角度。 |
| `system.canvas.strokeCount` | 独立 `.pencilOnly` 画布的 PencilKit 代理回调与实际笔画数。 |
| `sdk.*` | App 内参数样本验证订阅、启停与丢弃。样本与 UIKit 回调进入同一个 UIView 绘制方法，检查移动和抬起形成的线段及取消后清空。 |
| `document.*` | 在第三块画布构建 PencilKit 的三点笔画，保存并复读，检查几何、压力、角度、笔画数和图像导出。 |

坐标以探针左上角为原点，按视图宽高归一化。时间为相对于首个系统触摸或悬停回调的秒数，SDK 样本使用各自轨迹的相对时间。角度为弧度，悬停距离是 UIKit 的归一化 `zOffset` 或 SDK 样本值。

设置 `P07_INTERACTIVE=1` 可在 Device Hub 里用普通手指模拟拖动做对照。拖过第一块 UIKit 区域和第二块 Pencil-only 画布，按回车采集。摘要应有 `fingerDrag: true`，且普通拖动保持 Pencil-only 画布笔画数为零。默认无头路径只验证 SDK 和文档，系统结果取决于实际的 UIKit 记录。

## 系统 Pencil 验收

`system.result: verified` 要求有原始类型 `2` 的接触、完整接触阶段、同一完整笔画中变化的压力与角度，以及带非零距离的悬停和移出。取消及原生 PencilKit 画布笔画各自报告。无样本时为 `unobserved`，只有部分证据时为 `partial`。设置 `P07_REQUIRE_SYSTEM=1` 可使系统未通过时返回退出码 3。原始记录与摘要仍保留。

Xcode 27.3 的 `simctl io` 提供显示、枚举和轮询操作。公开输入 API 未发现可发送带压力与倾角的 Pencil 样本。公开实验中的虚拟数位板依赖私有 HID 权限，此探针使用常规、临时的 App 安装和 UIKit API。系统 Pencil 仍需由独立输入源提供实测。此前 iPhone 17 的 SDK 轨迹及 PencilKit 文档回放已通过。 [虚拟数位板实验](https://github.com/auto-mobile-oss/auto-mobile/issues/13083)
