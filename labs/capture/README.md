# P04 相机回调与像素解码

从仓库根目录运行 `labs/capture/test.sh`。脚本编译样例、启动全新的 iPhone 18 Pro 模拟器、运行测试并输出脱敏结果，退出时删除该模拟器。可用 `P04_DEVICE_TYPE` 和 `P04_RUNTIME` 指定本机已有的机型与运行时。

样例注册真实 `AVCaptureVideoDataOutput` 和应用自身的 delegate。显式链接的适配器将 Frame v1 的 BGRA 行复制到 `CVPixelBuffer`，用单调纳秒时间生成 `CMSampleBuffer`，并在输出登记的串行队列调用原 delegate。delegate 使用 Vision 从像素解码。适配器没有捕获连接，回调的 connection 参数为空，样例 delegate 不读取它。

Input v1 的 `prepare` 在采集开始前绑定一个已注册 delegate 的输出，`start` 开启送帧，`stop` 在同一串行队列关闭送帧。三者返回送达层、订阅状态、运行状态和累计送达数。源在同步送帧返回前须持有帧字节。序号由源提供，当前适配器按队列接收次序交付，序号不传给 delegate。

联调时运行 `labs/capture/build.sh /绝对路径/CaptureProbe.app`。应用 ID 是 `dev.apploop.captureprobe`，以 `SIMCTL_CHILD_AL_EXTERNAL=1` 启动。应用注册输出后，可在同一进程通过导出符号 `ALDeliver(const unsigned char *bgra, int width, int height)` 送入紧密排列的 BGRA。外部模式将成功解码的值逐行写入应用的数据容器 `Documents/decoded.txt`，供合成数据联调使用。独立测试只输出验证结果，删除原始解码文件。

测试用内存生成的 640×480 二维码承载随机 UUID，再发送纯白帧、截断帧和停止后的帧。预期收到两个回调且队列正确，二维码解码与生成值一致，纯白帧无新增结果，截断帧被拒绝，停止后回调数保持不变。

未覆盖 AVFoundation 会话连接、框架内部输出投递、设备输入、预览、权限与动态加载。测试通过仅证明显式链接适配器到样例应用 delegate 的独立路径。

## 实测环境

arm64 Mac，macOS 27.2.1 (26B131)，Xcode 27.3 (27C47)，iOS 27.3 Simulator (24C64)，iPhone 18 Pro。

首轮启动因缺少 Scene 生命周期退出。集成修复后，iPhone 17、iOS 27.3 运行通过。默认 Vision 配置两次报错，当前探针固定 CPU 和已弃用的 revision 1 用于验证。迁移到受支持的解码配置后需重跑。实际结果见 [P0 记录](../../docs/06-p0.md)。
