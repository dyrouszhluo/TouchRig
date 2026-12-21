# 复验 AppLoop

在 Apple Silicon Mac 上从仓库根目录执行。便携版的 `runtime/` 包含设备检查脚本。执行主机全量测试、Git 打包或修改示例前，请先解压独立的源码 ZIP，避免把构建缓存写入已安装的 Skill。先检查本机，再按需选用设备、浏览器和签名测试。每组设备实验串行运行，给每个任务独立的输出目录，避免多个构建同时争用模拟器。只在已评审的项目里运行 Xcode 构建阶段和 Gradle 脚本。

## 1. 主机、Skill 和 MCP

准备 Python 3.9+、Git、完整 Xcode、Node.js 和 Ruby。主机脚本单独创建状态目录，不需要手机、商店账号或授权传感器。它会跑 Python 测试、Swift 和 Objective-C 探针、伴侣协议、分发沙箱、前端语法与便携 Skill 冒烟测试。Android 和相册的设备测试默认跳过，见下文。

```sh
tools/check-host.sh
bin/apploop --version
bin/apploop --json describe --profile core
bin/apploop setup --target codex
```

[独立 MCP 客户端](../integration/p1/README.md)需要 Python MCP SDK，以下使用临时依赖环境。它检查工具目录、CLI 和 MCP 的运行 ID 与结果、同一请求重放、冲突处理、分片产物与非法路径拒绝。

```sh
uv run --with mcp==1.30.0 python -B integration/p1/verify_mcp.py \
  --apploop "$PWD/bin/apploop" --project "$PWD"
```

## 2. iOS 故障、媒体与输入

要求可用的 iPhone 和 iPad 模拟器 runtime。下列命令仅使用合成媒体，录音测试会在临时位置写入合成波形。检查报告中的输入来源、实际接收层、断言和清理状态。

```sh
out="$(mktemp -d)"
ci/check.sh "$out/scan" scan-login scan-success scan-blank
ci/check-inputs.sh
python3 -B integration/p2/capture/check.py
python3 -B integration/capture-kit/check.py
APPLOOP_P06_LIVE_SIM=1 python3 -B -m unittest discover -s labs/photos -p test_photos.py
python3 -B integration/studio/ipad/check.py
python3 -B integration/mac_runner/check_ios.py
```

用缺陷变体检查测试能否发现真正的业务故障。第一条场景命令预期退出码为 1。先确认相机和请求断言已通过，失败项仅涉及重试按钮与加载指示器。第二条保留原先的场景和断言，用新请求关联前一次失败。

```sh
out="$(mktemp -d)"
bin/apploop --json scenario run scan-login --variant buggy --request-id "$(uuidgen)" > "$out/before.json" || test "$?" = 1
parent="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["runId"])' "$out/before.json")"
bin/apploop --json scenario run scan-login --variant fixed --parent-run "$parent" \
  --request-id "$(uuidgen)" > "$out/after.json"
```

[原生 iPad 伴侣](native-pencil.md)可以用[传输探针](../integration/pencil-native/README.md)连接专用 iPad 模拟器，检查相同笔迹重放、文档回执和撤销。设备上的真实笔输入仍需配对实体 iPad。只有在明确获准短时物理采集、周围人员知情且数据留在本机时，才运行 `python3 -B integration/p2/live_receipts.py --device both --allow-device`，检查应用端的格式与计数。省去两个参数会使用合成媒体。

[崩溃复测](13-diagnostics.md)需要本机可读取刚生成的模拟器崩溃报告。下列第一条命令只在临时副本的 HTTP 500 分支触发一次真实 Swift 崩溃，再恢复原始文件，关联前次运行验证七条断言。第二条在两个模拟器上检查合成媒体、落笔和撤销后的第一张预览。两条命令都不打开物理传感器。

```sh
python3 -B integration/p1/verify_crash.py
python3 -B integration/p2/check_sessions.py
```

[媒体和实时状态联合测试](../integration/p2/README.md)在同一台专用 iPad 模拟器上同时启用合成相机和麦克风。在应用持续接收音视频时切换页面，检查同一进程的新状态与两路应用回调，再关闭输入和回收设备。

```sh
python3 -B integration/p2/check_media_runtime.py
```

## 3. Android 与双端 CI

准备 [SDK、ADB 和 AVD](android.md)、[JDK 与 Gradle](gradle.md)。令 `AVD` 为本机授权使用的测试配置名。首次构建允许 Gradle 从项目配置的仓库获取依赖。已有缓存时给构建和双端脚本添加 `--offline`。

```sh
bin/apploop android doctor --path examples/android-lab
bin/apploop android avds
bin/apploop android build --path examples/android-lab
APPLOOP_ANDROID_SMOKE_AVD="$AVD" python3 -B -m unittest discover -s tests -p test_android_smoke.py
ci/check-mobile.sh --project "$PWD" --avd "$AVD" --include-recovery --output-dir "$(mktemp -d)/mobile"
```

[双端脚本](mobile-ci.md)独立构建、启动和回收设备。在 `mobile.json` 中核对两个平台均通过 9 步、35 条断言、重置以及清理。Android 还需要通过登录按钮点击和已登录界面检查。加上 `--include-recovery` 后，每端还需通过 11 步、45 条断言和再次重置。JUnit 按阶段计数，双端默认 7 项，扩展时 9 项。缺少一个平台时可选择 `--ios-only` 或 `--android-only` 并记录跳过范围。

## 4. 画布与设备交互

- 使用 Playwright 运行 `python3 -B integration/studio/watch.py`。再加 `--webkit` 验证另一浏览器。这里使用本地替身，检查已有设备不会自动取图、租约切换、迟到的画面和主动停止。
- 使用 `python3 -B integration/studio/demo.py --avd "$AVD"` 从临时工程启动[双端演示](../integration/studio/mobile.md)。点击登录、观察 Android 画面、发送一笔合成笔迹、执行两套业务回归、下载并核对 JSON，再从页面结束演示。该路径要求离线 Gradle 依赖。

- 按[浏览器说明](../integration/studio/README.md)准备 Playwright。运行 `integration/studio/check.py`，再按需用 `--webkit` 或 `--simulator` 验证第二个浏览器或真实模拟器。验证窄屏布局、缩放拖动、重新打开和配对撤销。
- [检查器](../integration/studio/inspectors.md)覆盖业务状态、Mock、虚拟 GATT 和图库。使用 `python3 integration/studio/attached.py --simulator` 验证已有模拟器的单帧读取和移除。
- [双端画布](../integration/studio/mobile.md)需明确指定一个演示会话和一个 Android 租约。脚本关闭自己的浏览器和服务。结束后调用者需停止所创建的两台设备并检查回收状态。

## 5. 交付与外部条件

| 验证范围 | 复验方法与判定 |
| --- | --- |
| 本地调度 | [Mac Runner](mac-runner.md)示例使用临时 Git 仓库和指定提交。[SSH 回环](../integration/mac_runner/ssh-check.md)覆盖固定主机密钥、请求重放和错误密钥拒绝。跨主机试运行还需单独配置接收账户和主机信任，检查中断后状态和回收。 |
| 发布检查 | [Android 签名验证](../integration/delivery/README.md)用临时证书检查 APK 与 AAB。[离线 Gradle 探针](../integration/delivery/gradle-release.md)从样例源码重新构建并签名 AAB。核对正确证书通过、错误指纹拒绝、Debug 桥拒绝、额外签名者拒绝。 |
| 流程与重试 | `python3 -B integration/delivery/cli_smoke.py` 验证本地沙箱的四阶段审批、回执查找与重放。它使用测试配置、临时制品和模拟分发端。 |
| 真机 | 选定已配对的测试机，得到具体授权后再按 [iOS](physical.md)、[真机测试计划](physical-tests.md) 或 [Android](android.md)执行。记录应用身份、目标类型、外设事件及回收结果，避免收集个人数据。 |
| 商店 | 由管理员按[发布说明](delivery.md)配置专用机、签名、包名和测试目的地。签名、上传、测试分发和正式发布逐项审核。只有平台回执和最终状态能证明对应操作完成。 |

## 6. 从固定提交打包

```sh
out="$(mktemp -d)"
python3 -B tools/package_release.py "$out/release"
(cd "$out/release" && shasum -a 256 -c SHA256SUMS)
unzip -q "$out/release/apploop-source.zip" -d "$out/test"
unzip -q "$out/release/apploop-skill.zip" -d "$out/test"
export APPLOOP="$out/test/apploop/scripts/apploop"
"$APPLOOP" --version
"$out/test/apploop/runtime/ci/check-mobile.sh" --project "$out/test/apploop-source" \
  --avd "$AVD" --include-recovery --output-dir "$out/mobile"
```

打包命令只读取 Git 已跟踪的干净 HEAD。未跟踪的文件不会进入快照。源码 ZIP 无 Git 元数据，要重新发布需从可信 Git 仓库构建。`release.json` 记录提交、逐文件摘要和执行权限。验收材料另存，排除用户媒体、设备标识、项目绝对路径、配对链接和凭据。
