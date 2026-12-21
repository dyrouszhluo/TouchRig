# 03 · iOS Simulator 增强层

> 本页保留设计阶段的调研记录。已落地的输入路径、系统边界和实测结果见 [P2 指南](09-p2.md) 与 [P2 验收](10-p2-acceptance.md)。

## 调研结论与证据范围

目标是让开发者选择“用这段视频扫码”“用这支笔写字”后，Device Manager 自动准备输入源、建立通道、启动目标、核验送达层。能力矩阵用于选择实现和解释失败，用户无须事先知道哪台模拟器支持什么。Android 后续单独适配。

本次只读检查本机 Xcode 27.3 (27C47)，已安装 iOS 27.2 和 27.3 Runtime，后者 build 24C64。检查了 simctl help launch、addmedia、io 和 SDK 的 UITouch.h、PKStrokePoint.h、XCUIAutomation 头文件。launch 帮助确认 SIMCTL_CHILD_ 前缀，addmedia 明确支持照片、视频和 Live Photo。未发现公开的 simctl io Pencil 操作。**未启动模拟器、编译或加载动态库。下列第三方结果未在本机复现。**

| 方向 | 证据与判断 | 落地选择 |
|---|---|---|
| 相机 | Apple [AVCam](https://developer.apple.com/documentation/avfoundation/avcam-building-a-camera-app) 明确提示模拟器无法访问设备相机。[VCam](https://github.com/daft2/VCam) 描述进程加载与共享内存帧环。[另一个开源实现](https://github.com/CarGuo/iOS-Simulator-Camera-Extend/blob/main/docs/permissions-and-flow.md) 描述 socket、预览和回调路径 | 优先验证进程内 AVFoundation 适配。直接配置 Mac 虚拟摄像头作为对照实验，不能仅按项目 README 承诺系统可见 |
| 录音 | Apple [模拟器环境配置](https://developer.apple.com/documentation/xcode/configuring-the-environment-of-a-simulated-device) 已提供 Sound Input。不同版本和宿主权限仍需验证 | 交互优先原生输入，自动化单独实现可重复的音频回放 |
| 相册 | 本机 simctl addmedia 有官方工具入口 | 导入后走真实选择器，分别测试 PhotoKit 读库、有限授权和用户取消 |
| Pencil | [AutoMobile 实验记录](https://github.com/kaeawc/auto-mobile/issues/13083) 报告在 Xcode 26.6、iPad Pro M5、26.5 模拟器通过虚拟 HID 数位板把压力、倾角与悬停送到 UIKit。[Ansight](https://www.ansight.ai/docs/sdk/ios/pencil) 也描述 HID + SDK 与框架回放两种路径 | 先重复 UIKit 层实验。iOS 27.3、iPhone 模型、PencilKit、挤压和旋转分别验证，不能从 iPad 结果外推 |
| 编译裁剪 | Apple [条件编译说明](https://developer.apple.com/documentation/xcode/running-code-on-a-specific-platform-or-os-version) | 已被移除的代码须在构建阶段恢复。动态加载只影响进程中存在的路径 |

## 1. 分清三个作用域

**构建期**。对获授权源码扫描 Swift 的 #if targetEnvironment(simulator)、Objective-C 的 TARGET_OS_SIMULATOR、构建排除项、包条件与二进制平台切片。输出文件、行号、条件、缺失符号和建议，不能自动删掉所有模拟器判断。有的判断保护的是模拟器无法链接的 API。

仅为选定采集入口建立 AppLoopDebug 配置。使用项目显式开关把业务调用编入模拟器版本，底层确实不可用的类型由同接口实现替代。保留标准 Debug、Release 条件。必要时在临时 worktree 生成可审查的最小源码差异并记录摘要。只有预编译真机二进制时要求提供 simulator slice 或源码，不能宣称注入会恢复缺失实现。

**设备期**。申请独占 UDID，启动后准备媒体目录、相册、设备输入与可选 Pencil helper。设备级输入会影响其他前台进程，必须使用隔离模拟器。禁止对用户日常模拟器施加全局启动环境。

**进程期**。在目标 App 下次启动时通过 simctl launch 的 SIMCTL_CHILD_DYLD_INSERT_LIBRARIES 环境传递受控的模拟器动态库位置，或由诊断构建显式链接相同适配器。引擎只接受预注册组件 ID，按构建摘要、平台和架构校验。每次冷启动重新握手。App 扩展、系统选择器和其他进程不自动继承覆盖范围。若加载不兼容，返回 LOAD_FAILED；改为显式链接必须在报告中标明。不要为该能力修改系统 Runtime 或关闭宿主安全保护。

## 2. 数据通道和生命周期

```text
Mac Core ──控制命令── Host Media Broker ──素材解码 / 摄像头 / 音频 / 笔迹
    │                       │
    │                 帧环 / PCM 队列 / 事件序列
    │                       ↓
    ├──启动配置── App 内 Simulator Bridge → 采集回调 → 业务代码
    ├──设备输入── Pencil Helper → UIKit → 原有绘图控件
    └──验证读取── UI Driver + 运行日志 + 可选 RuntimeKit
```

- **控制面**。每个 session 独立端点和短期凭证。先验证应用容器可达性，优先私有 Unix socket，失败再验证仅回环地址的认证连接。HELLO 携带协议、build、pid、适配器版本和支持的输出类型。双方确认 CONFIG 后发送 READY。消费者订阅完毕后才 PLAY，避免首个二维码在页面打开前丢失。
- **数据面**。P0 先用 socket 验证帧正确性，测量后决定是否使用应用容器内可共享的 mmap 环形缓冲区。不能假设不同进程一定能打开同一路径。720p BGRA 每帧约 3.52 MiB，30 fps 单次搬运约 105 MiB/s，三槽约 10.55 MiB。多设备优先评估 NV12、源复用和按需解码。媒体不得走 MCP JSON。
- **时序**。帧头含 streamId、generation、seq、PTS、宽高、行跨度、像素格式、方向和镜像。以单调时钟调度，实时预览丢旧帧，可复现回放按消费确认推进。消费者持有帧时不可覆写。音频独立记录采样位置和中断，笔迹有序保留 down/up/cancel。切源递增 generation，拒绝旧帧。
- **恢复**。注入后首次事件、帧数、丢帧、延迟和断流独立记录。启动失败、App 重启、租约撤销均停止推流，关闭句柄、回收临时文件。重新启动要换令牌。缺失必要输出时提前失败，不能回填假成功。

## 3. 相机的具体实现顺序

1. 用最小测试 App 记录未增强基线。分别观测设备发现、输入创建、会话连接、预览、输出注册和 start/stop 生命周期。确认失败位置，避免替换已正常工作的部分。
2. 第一条链只实现单路后置视频。进程适配器对该虚拟会话提供设备描述和输入，按应用指定的像素格式生成 CVPixelBuffer 和带时间戳的 CMSampleBuffer，送到原 AVCaptureVideoDataOutput delegate 指定队列。独立记录回调次数和应用解码结果。框架内部对象无法兼容时，以链接式适配作为单独测试级别。
3. 预览从同一帧源渲染，核对裁剪、旋转、镜像、前后台与前后摄切换。预览成功不代表输出回调成功。拍照后续单测 AVCapturePhotoOutput 的请求、回调、方向、元数据及错误；视频录制另验音画同步和文件可读性。
4. 若应用只使用 AVCaptureMetadataOutput，宿主识别后发送元数据只能验证回调后的业务。系统识别器的正确性单列真机测试。UIImagePickerController、VisionKit、WebRTC、多摄、深度和 AR 均需独立兼容性用例。
5. Mac 相机授权、模拟器 App 授权及场景模拟拒绝分开记录。使用素材不应打开实体相机。模拟拒绝不能证明系统权限弹窗正常。

## 4. 录音与相册

- 录音基线用 Mac Sound Input，分别测 AVAudioRecorder 文件和 AVAudioEngine 输入 tap。自动化以固定长度、已知频率 WAV 为源，按应用请求重采样、转换声道和缓冲区。优先验证可路由虚拟音频设备的隔离性。若使用进程内 PCM 适配，只声明到达的消费者。以频谱、时长、采样率、中断恢复和双实例串音做断言。禁止静默修改 Mac 全局默认输入。
- 相册在临时模拟器执行 simctl addmedia，等待索引完成再操作真实 PhotosPicker 或 PHPicker。用唯一图像标记校验选中结果，避免依赖库顺序。单测选取、取消、有限访问、拒绝读库、视频、Live Photo。选择器与 App 直接访问图库分别断言。清理由回收临时设备完成。
- 需要端到端联动时，场景先拍照，再写入相册，再从选择器读回，校验内容标记与方向。报告明确哪段为虚拟采集、哪段为系统行为。

## 5. Pencil 独立研究线

输入源为录制的 iPad 笔迹、数位板或参数生成器。统一格式包含 phase、pointerId、相对时间、归一化坐标、force、altitude、azimuth、hoverDistance 和可选 roll。保存坐标系与单位，按画布缩放、方向和目标窗口反算坐标。真实 Pencil 与 iPhone 的物理配对不在该目标内。

| 层 | 方法与验收 | 不能据此声称 |
|---|---|---|
| A · 系统输入 | 在独立模拟器内验证虚拟 HID digitizer helper。未链接业务 SDK 的探针 UIView 必须收到 pencil 类型、非恒定压力、角度和正确阶段。悬停另测 recognizer 的 zOffset | 所有模拟器版本或手机型号均支持 |
| B · App 内事件适配 | 用已注册测试视图与 SDK 补充笔属性，检查原有绘图处理器收到样本，标明哪些字段由 SDK 提供 | 全系统已识别 Pencil |
| C · 文档回放 | 用 PKStrokePoint / PKStrokePath 构造笔画，检查保存、撤销、导出与几何结果。参见 [Apple PencilKit](https://developer.apple.com/videos/play/wwdc2020/10107/) | UIKit 输入路径已验证 |

对照实验先在同 Runtime 的 iPad Pro 和 iPhone 上分别用手指、虚拟笔执行相同轨迹，再比较原生 UIView、只接受 Pencil 的 PKCanvasView 和真实业务画布。记录 hit-test、touch.type、force 曲线、角度、取消、同屏手指与笔的区分。若 iPhone 上 UIView 已收到 pencil 但业务无响应，才检查业务机型判断和编译裁剪。若 UIKit 层无事件，优先定位设备输入层。不得用普通拖动或直接写入笔画替代 A 层验收。

依赖非公开接口的实验组件独立打包、默认关闭、按 Xcode 与 Runtime build 开启白名单。升级后先跑探针，未知版本不承诺兼容。开源前复核依赖与分发条件，不打包 Apple 系统组件或公司私有实现。蓝牙后续沿用通道协议，先实现虚拟外设状态机与 GATT 回放，射频行为交给真机。
