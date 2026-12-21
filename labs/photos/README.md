# P06 图库探针

运行 `python3 -B -m unittest discover -s labs/photos -v` 测试标记编解码和内存图库。设置 APPLOOP_P06_LIVE_SIM=1 额外创建一次性设备、生成合成图片和视频并通过 simctl addmedia 导入，测试结束回收。

实时用例中的 selected 仅统计授权后 PhotoKit 读回的素材标记。PHPicker 的空结果由程序主动调用代理验证，不等同于真实用户点选或取消。真实点选和取消由下方界面验收覆盖。若导入超时则该项不通过。

## PHPicker 界面验收

```sh
python3 -B labs/photos/run_picker_ui.py "$EVIDENCE_DIR"
```

从运行包根目录执行，指定尚未创建的证据目录。命令使用 Xcode 和可用的 iOS Simulator runtime，在一次性设备中仅导入一张随机标记图片。XCUITest 打开系统 PHPicker，点取消，随后再次打开并点选图片。验收检查取消时结果为空，点选后应用从 `PHPickerResult.itemProvider` 读出的像素标记与本次导入标记一致，并记录两个回调时图库读取权限均为 `notDetermined`。证据目录保存测试日志、XCTest 结果和应用记录。
