# 模拟器输入探针

把 `RUNTIME` 设为技能目录中 `runtime` 的绝对路径。源码仓库使用仓库根目录。探针新建并回收专用模拟器，结果用于验证输入通道。

## 视频和音频

交互调试优先参考 [Studio 会话](studio.md)。以下命令只用合成源，分别检查独立的音视频回调，及一个采集会话同时驱动预览、相机与麦克风。

```sh
python3 "$RUNTIME/integration/p2/live_receipts.py"
python3 "$RUNTIME/integration/p2/capture/check.py"
```

授权实测时仅向第一个命令添加 `--device camera --allow-device`、`--device microphone --allow-device` 或 `--device both --allow-device`。只打开取得用户明确同意的输入。macOS 可能提示授权。流在内存中传输，报告只保留计数与格式。实时视频只保留最新帧，音频按有界队列分发，验收不覆盖连续录制质量或音画同步。

短时无损测试要求 `audioPackets`、`audioReceived`、`audioDelivered` 和应用回调次数相同。发送前单列 `audioHostDropped`。接收后的 `audioDropped` 按队列溢出、连接中断、回调失败分别对应 `audioQueueDropped`、`audioDisconnectDropped`、`audioDeliveryDropped`。只要有丢包就报告实际值。持续过载时有界队列仍可能丢包。

旧版合成文件回放可运行 `python3 "$RUNTIME/providers/ios-camera/verify.py"`。其文件式设备模式会在模拟器中临时写入采集内容，验证内存中继请用上面的 P2 命令。

## Pencil 与触摸

```sh
bash "$RUNTIME/labs/pencil/run.sh" "$EVIDENCE_DIR"
```

提供尚未创建的证据目录。此探针检查应用内笔迹回放，分别记录系统实际产生的 Pencil 回调及 PencilKit 画布证据。回放通过仅说明应用内回放可用。需要检查原生输入时，查阅运行包中的 `labs/pencil/README.md` 选择交互模式或要求严格系统证据。

## 图库与编译条件

```sh
cd "$RUNTIME"
python3 -B -m unittest discover -s labs/photos -v
python3 -m unittest discover -s labs/conditional/tests -v
python3 labs/conditional/conditional_diag.py --project labs/conditional/fixtures/compiled_out --configuration Debug --sdk iphonesimulator --arch arm64
```

图库默认测试内存编解码。仅显式设置 `APPLOOP_P06_LIVE_SIM=1` 才创建模拟器并导入合成素材；授权后读回标记不能证明用户实际完成点选或取消。编译诊断使用最小 project.json 快照，不解析任意 Xcode 工程的全部条件，也不启动应用。选择与本机匹配的架构。

通过 `python3 -B "$RUNTIME/labs/photos/run_picker_ui.py" "$EVIDENCE_DIR"` 单独执行真实 PHPicker 取消和点选验收。此检查在一次性模拟器导入一张合成图片，并在未授予 PhotoKit 读取权限时校验应用收到的像素标记。
