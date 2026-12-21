"""Run the bundled iPad and Android labs in a private local Canvas."""

from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import signal
import sys
import tempfile
from types import SimpleNamespace

from apploop.android_emulator import AVD
from apploop.package_files import _copy_filtered_tree
from apploop.studio import serve_mobile_lab

from .check import LAB, PACKAGE, ROOT, Failure, Runner, Target, code, require


def _say(message):
    print(message, file=sys.stderr, flush=True)


def _copy_fixtures(project):
    for relative in (LAB, "providers/android-runtime"):
        source = ROOT / relative
        require(source.resolve() == source and source.is_dir(), "LAB_FIXTURE_UNAVAILABLE")
        destination = project / relative
        destination.mkdir(parents=True)
        _copy_filtered_tree(source, destination)


def _restore_home(previous):
    if previous is None:
        os.environ.pop("APPLOOP_HOME", None)
    else:
        os.environ["APPLOOP_HOME"] = previous


def _cleanup(working, targets):
    failed = False
    for target in targets:
        try:
            target.cleanup()
        except Failure as error:
            _say(code(str(error), "LAB_CLEANUP_FAILED"))
            failed = True
        except Exception:
            _say("LAB_CLEANUP_FAILED")
            failed = True
    if not failed:
        try:
            shutil.rmtree(working)
            return True
        except OSError:
            _say("LAB_CLEANUP_FAILED")
    _say(f"清理未确认，保留工作目录 {working}")
    return False


def _supervise(project, runner, android, ios, open_browser):
    _copy_fixtures(project)
    _say("正在离线构建 Android Lab 并启动专用模拟器…")
    android.prepare_android()
    android.wait_android_resource(f"{PACKAGE}:id/loginButton")

    _say("Android Lab 已就绪，正在启动 iPad Input Lab…")
    ios.prepare_ios("--model", "ipad", "--camera", "off", "--microphone", "off", "--ttl", "1800")
    require(not runner.cancelled.is_set(), "CANCELLED")

    _say("iPad Input Lab 已就绪。演示最多 15 分钟，可在网页结束或按 Control-C 回收设备。")
    result = serve_mobile_lab(project, ios.session, android.serial, android.lease,
                              open_browser=open_browser, stop_event=runner.cancelled)
    require(result == 0, "LAB_CANVAS_FAILED")


def run(avd: str, *, open_browser: bool = True) -> int:
    if not isinstance(avd, str) or not AVD.fullmatch(avd):
        _say("ANDROID_AVD_INVALID")
        return 1
    try:
        working = Path(tempfile.mkdtemp(prefix="apploop-mobile-lab-")).resolve()
    except OSError:
        _say("LAB_WORKSPACE_UNAVAILABLE")
        return 1

    runner = None
    targets = []
    error = None
    with ExitStack() as restore:
        try:
            project = working / "apploop"
            home = working / "state"
            home.mkdir(mode=0o700)
            args = SimpleNamespace(project=project, avd=avd, apk=None, offline=True)
            runner = Runner(args, str(home), executable=ROOT / "bin/apploop")
            for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                previous = signal.signal(signum, runner.stop_signal)
                restore.callback(signal.signal, signum, previous)
            restore.callback(_restore_home, os.environ.get("APPLOOP_HOME"))
            os.environ["APPLOOP_HOME"] = str(home)
            android = Target(runner, "android", True)
            ios = Target(runner, "ios", True)
            targets = [android, ios]
            _supervise(project, runner, android, ios, open_browser)
        except Failure as failure:
            error = code(str(failure), "LAB_FAILED")
        except Exception:
            error = "LAB_FAILED"
        finally:
            _say("正在回收本次演示创建的资源…")
            cleaned = _cleanup(working, targets)
            if cleaned:
                _say("清理完成，临时工作目录已移除。")

    if error and error != "CANCELLED":
        _say(error)
        if error in ("ANDROID_AVD_UNKNOWN", "ANDROID_SDK_UNAVAILABLE", "ANDROID_AVD_UNAVAILABLE"):
            _say("请检查 SDK 和测试配置，运行 apploop android avds 查看可用的 AVD。")
        elif error.startswith("ANDROID_BUILD") or error.startswith("GRADLE"):
            _say("演示只使用离线构建。请按 Gradle 指南准备 JDK、SDK 和 Android Lab 的依赖缓存。")
        return 1
    if not cleaned:
        return 1
    if runner and runner.interrupt == signal.SIGINT:
        return 0
    if runner and runner.interrupt is not None:
        _say("CANCELLED")
        return 128 + runner.interrupt
    if error:
        _say(error)
        return 1
    return 0
