# 从提交回执追踪一次发布

先在管理员生产 profile 中指定 `observer` 的绝对路径与 `healthPolicy`。两者由创建计划时的指纹固定。程序必须在仓库外并满足 delivery 的管理员文件约束。为它单独配置只读凭据。Agent 不能通过工具参数替换观察程序或传入自报指标。

```json
{
  "observer": "/opt/touchrig/bin/observe-release",
  "healthPolicy": {
    "markets": ["US"],
    "observationHours": 24,
    "maxEvidenceAgeHours": 6,
    "metrics": {
      "launch": {"minSamples": 500, "maxAnomalyRate": 0.02},
      "crash": {"minSamples": 500, "maxAnomalyRate": 0.01},
      "criticalPath": {"minSamples": 100, "maxAnomalyRate": 0.05}
    }
  }
}
```

阈值仅用于演示。Android 还需配置 anr 指标。平台、应用、版本和构建来自提交时保留的内测目标。Android 以 versionCode 的十进制字符串同时填充 version 和 build。

有提交回执后运行 `bin/apploop --json delivery observe --delivery-id "$ID"`，或调用 `apploop_delivery_observe`。该命令会启动受信任的只读程序，不执行分发。普通 status 和 project state 不会启动它。

程序接收 `observe REQUEST.json`。请求含 deliveryId、receiptSha256、target 和 policy。按精确版本与市场查询审核、可用性、实装和遥测。输出单个 JSON 对象，字段 requestSha256 是请求文件原始字节的 SHA-256 小写十六进制，observation 遵循[指标协议](release-health.md)。总计不超过 256 KiB。摘要用于关联请求，可信度取决于管理员部署的观察程序和数据源。仓库没有内置线上遥测账号或通用指标采集器。

提交成功并不表示已公开。只在 proceed 为 true 时允许后续人工评估。未知、缺证、观察程序失败或 pause 为 true 都应停止自动推进。将异常返回的 reproTask 交给调试 Agent，按 provenance 定位源码和制品，在隔离环境复现并补回归测试。任务描述不能直接作为命令执行。观察不会写入交付账本、暂停商店灰度或回退已安装版本。CI 应保存本次结果并在下次推进前重新观察。
