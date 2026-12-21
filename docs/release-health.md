# 公开版本观察

每份结果分别提供 `review`、`availability`、`installedSmoke` 和 `health`。取样前先核对商店、应用标识、公开版本和构建，以及实际测试使用的市场。商店审核通过只更新 `review`。可下载状态来自目标市场的商店检查。安装冒烟使用该市场实际下载的版本与构建，验证启动和关键路径。

## 观察策略与数据

[策略示例](../examples/release-health/policy.json)将 `platform`、`appId`、`version` 和 `build` 绑定到一组目标市场。Android 的 `build` 使用字符串形式的 `versionCode`。iOS 使用构建号字符串。`markets` 使用大写的两字母市场代码。观察时段从 `publishedAt` 开始，持续 `observationHours` 小时。`maxEvidenceAgeHours` 限制快照和各指标窗口结束时间的证据年龄，默认等于 `observationHours`。时长为 1 至 8760 范围内的整数小时。

[观测示例](../examples/release-health/observation.json)包含相同的版本身份和 UTC 时间戳。使用 `observedAt` 记录获取状态的时间。发布前省略 `publishedAt`，此时可以记录审核状态。发布后，每个市场可以同时提供以下状态与指标。

| 字段 | 可用值或数据 |
| --- | --- |
| `review` | `approved`、`pending`、`rejected` 或 `unknown`，位于观测顶层 |
| `availability` | `available`、`unavailable` 或 `unknown` |
| `installedSmoke` | `passed`、`failed` 或 `unknown` |
| `metrics` | `launch`、`crash`、`criticalPath`，以及 Android 必需的 `anr` |

每个指标用 `samples` 表示该市场、该构建、该窗口、该指标的分母，`anomalies` 表示分母中出现异常的数量。上游应采用稳定的分母定义，例如失败启动次数与启动尝试次数，或发生崩溃的会话数与观察的会话数。不同市场、构建与指标分别计数。政策按指标配置 `minSamples` 与 `maxAnomalyRate`，异常率严格大于阈值时判定异常。窗口使用 UTC `windowStart` 和 `windowEnd`。健康结论需要覆盖完整的观察期。观察期内的部分窗口达到最小样本并超过阈值时即可暂停。

缺记录、过期、样本不足或窗口不符合要求时，相关结果为 `unknown`。每个市场都达到要求后，才能获得总体正向状态。快照时间晚于可信评估时间、运行身份不匹配、证据结构无效时请求失败。

## 结果与后续处理

`pause: true` 表示检测到确切失败。结果附带 `reproTask`，保留最多 24 条由市场代码、检查项和结果组成的复现信号。复现时在指定市场重新下载并核对构建，按失败检查项复跑冒烟或关键路径。收集复验摘要时使用聚合计数与脱敏信息。

只有观察期结束、所有状态为正向且证据仍在有效期内时，`proceed` 才为 `true`。未知状态会阻止后续自动推进。观察器只产出本地评估。调整商店灰度需要平台支持和独立授权。已安装版本的恢复需要另行处理。

实时 CLI 与 MCP 调用见[发布观察入口](observation.md)。

## 回放示例

在仓库根目录运行下列命令，以样例快照时间回放评估。示例输出的审核为 `approved`、可用性为 `available`、安装冒烟为 `unknown`，美国市场崩溃率超标导致健康状态为 `anomalous` 并生成复现任务。

```sh
python3 - <<'PY'
import json
from pathlib import Path

from apploop.release_health import evaluate

directory = Path("examples/release-health")
policy = json.loads((directory / "policy.json").read_text())
observation = json.loads((directory / "observation.json").read_text())
print(json.dumps(evaluate(policy, observation), indent=2))
PY
```

实时调用向 `evaluate` 传递可信 UTC `now`。省略 `now` 会按快照时间回放，在回放中证据年龄也按该时间计算。
