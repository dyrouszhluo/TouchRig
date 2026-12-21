"""Android SDK discovery and bounded subprocess I/O."""

import os
from pathlib import Path
import re
import selectors
import shutil
import subprocess
from time import monotonic

from .extension_api import Fault


_TOOL_PATHS = {"adb": "platform-tools/adb", "emulator": "emulator/emulator"}


def sdk_tool(name):
    env = android_env()
    root = env.get("ANDROID_HOME") or env.get("ANDROID_SDK_ROOT")
    sdk = Path(root).expanduser() if root else Path.home() / "Library/Android/sdk"
    candidate = sdk / _TOOL_PATHS[name]
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate.resolve())
    executable = shutil.which(name) if root is None else None
    if executable:
        return str(Path(executable).resolve())
    raise Fault("ANDROID_SDK_UNAVAILABLE", f"Android SDK tool {name} is unavailable.", 3)


def _local_toolchain(env):
    """Opt-in, user-owned toolchain for AppLoop Android children only.

    Read a version directory name, never evaluate shell text or load a project
    environment. An explicitly selected Android SDK always takes precedence.
    """
    if (env.get("ANDROID_HOME") or env.get("ANDROID_SDK_ROOT")
            or env.get("APPLOOP_ANDROID_TOOLCHAIN") == "system"):
        return
    root = Path.home() / ".apploop" / "toolchains" / "android"
    marker = root / "active-gradle"
    try:
        for item in (root, marker):
            info = item.lstat()
            if item.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o022:
                return
        if not marker.is_file() or info.st_size > 80:
            return
        version = marker.read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        return
    if not re.fullmatch(r"gradle-[0-9]+(?:[.][0-9]+){1,2}", version):
        return
    if not (root / "sdk").is_dir():
        return
    env["ANDROID_HOME"] = env["ANDROID_SDK_ROOT"] = str(root / "sdk")
    for key, value in (("JAVA_HOME", root / "jdk/Contents/Home"),
                       ("GRADLE_HOME", root / version),
                       ("GRADLE_USER_HOME", root / "gradle-home"),
                       ("ANDROID_USER_HOME", root / "user")):
        if not env.get(key):
            env[key] = str(value)
    if not env.get("ANDROID_AVD_HOME"):
        env["ANDROID_AVD_HOME"] = str(Path(env["ANDROID_USER_HOME"]) / "avd")


def android_env():
    env = os.environ.copy()
    _local_toolchain(env)
    for key in ("ADB_SERVER_SOCKET", "ANDROID_ADB_SERVER_ADDRESS", "ANDROID_ADB_SERVER_PORT",
                "ADB_SERVER_PORT", "ANDROID_SERIAL", "ADB_LOCAL_TRANSPORT_MAX_PORT"):
        env.pop(key, None)
    return env


def command(argv, *, timeout=15, limit=256 * 1024, input_file=None):
    """Collect bounded stdout. Stderr may contain private SDK paths or app data."""
    try:
        stdin = subprocess.DEVNULL if input_file is None else input_file
        process = subprocess.Popen(argv, env=android_env(), stdin=stdin,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        raise Fault("ANDROID_COMMAND_UNAVAILABLE", "An Android command could not start.", 3) from None
    deadline = monotonic() + timeout
    data = bytearray()
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise subprocess.TimeoutExpired(argv, timeout)
                chunk = os.read(process.stdout.fileno(), min(65536, limit - len(data) + 1))
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > limit:
                    raise Fault("ANDROID_OUTPUT_LIMIT", "Android command output exceeded its limit.", 4)
        status = process.wait(timeout=max(0, deadline - monotonic()))
        return status, bytes(data)
    except subprocess.TimeoutExpired:
        raise Fault("ANDROID_COMMAND_TIMEOUT", "The Android command timed out.", 4) from None
    finally:
        process.stdout.close()
        if process.poll() is None:
            process.kill()
            process.wait()


def adb(*args, serial=None, **kwargs):
    target = ["-s", serial] if serial is not None else []
    return command([sdk_tool("adb"), *target, *args], **kwargs)
