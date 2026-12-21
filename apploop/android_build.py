"""Android Gradle Debug build and toolchain doctor tools for AppLoop."""

from __future__ import annotations

import hashlib
import math
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

from .android_wire import android_env
from .extension_api import Fault, tool

DEFAULT_BUILD_TIMEOUT = 300.0
MIN_BUILD_TIMEOUT = 1.0
MAX_BUILD_TIMEOUT = 1800.0
VERSION_TIMEOUT = 15.0
DOCTOR_CMD_TIMEOUT = 5.0
POLL_INTERVAL = 0.05
STALE_MTIME_TOLERANCE = 1.0
MAX_DIAG_CHARS = 280

_MODULE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_FLAVOR_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_GRADLE_VERSION_RE = re.compile(r"Gradle\s+([0-9][0-9A-Za-z._-]*)")
_JAVA_VERSION_RE = re.compile(r'version\s+"([^"]+)"')
_ADB_VERSION_RE = re.compile(r"Android Debug Bridge version\s+([0-9][0-9A-Za-z._-]*)")

_URL_RE = re.compile(r"(?:https?|ftp|ssh|file)://\S+", re.IGNORECASE)
_CRED_RE = re.compile(
    r"(?i)\b(?:password|passwd|pwd|secret|token|apikey|api_key|authorization|bearer)\s*[:=]\s*\S+"
)
_USERINFO_RE = re.compile(r"\b[^/\s:@]+:[^/\s@]+@")
_ABS_PATH_RE = re.compile(r"(?:/[A-Za-z0-9._-]+){2,}")

NONEMPTY = {"type": "string", "minLength": 1}

TOOLS = [
    tool(
        "android_build",
        "Build an Android Debug APK using a project-relative Gradle wrapper or gradle on PATH.",
        {
            "path": {
                **NONEMPTY,
                "description": "Project-relative Gradle project directory (default '.').",
                "default": ".",
            },
            "module": {
                **NONEMPTY,
                "description": "Gradle module name, e.g. 'app' or ':feature:demo' (default 'app').",
                "default": "app",
            },
            "flavor": {
                **NONEMPTY,
                "description": "Optional product flavor name; build type is always constrained to Debug.",
            },
            "offline": {
                "type": "boolean",
                "description": "Pass --offline to Gradle.",
                "default": False,
            },
            "timeoutSeconds": {
                "type": "number",
                "minimum": MIN_BUILD_TIMEOUT,
                "maximum": MAX_BUILD_TIMEOUT,
                "description": "Bounded Gradle build timeout in seconds.",
                "default": DEFAULT_BUILD_TIMEOUT,
            },
        },
        required=(),
    ),
    tool(
        "android_doctor",
        "Check local Android build prerequisites (Gradle wrapper, Gradle, JDK, SDK, adb, emulator).",
        {
            "path": {
                **NONEMPTY,
                "description": "Project-relative Gradle project directory to inspect for gradlew (default '.').",
                "default": ".",
            },
        },
        required=(),
    ),
]


def handle(name: str, args: dict[str, Any], project: Path, home: Path) -> dict[str, Any]:
    """Dispatch android_build and android_doctor tool calls."""
    if not isinstance(args, dict):
        raise Fault("INVALID_ARGUMENT", "Tool arguments must be a JSON object.", 2)
    project_root = Path(project).resolve()
    if not project_root.is_dir():
        raise Fault("INVALID_PROJECT", "Project directory is not available.", 2)
    _ = Path(home)

    if name == "android_build":
        return _handle_android_build(args, project_root)
    if name == "android_doctor":
        return _handle_android_doctor(args, project_root)
    raise Fault("UNKNOWN_TOOL", "Unknown Android build tool.", 2)


def _validate_rel_path_str(raw: Any, field_name: str, default: str = ".") -> str:
    if raw is None:
        return default
    if not isinstance(raw, str):
        raise Fault("INVALID_ARGUMENT", f"'{field_name}' must be a string.", 2)
    value = raw.strip()
    if not value:
        raise Fault("INVALID_ARGUMENT", f"'{field_name}' must not be empty.", 2)
    if "\x00" in value or "\\" in value or value.startswith("/"):
        raise Fault("INVALID_ARGUMENT", f"'{field_name}' must be a project-relative path.", 2)
    parts = value.split("/")
    if any(part == ".." for part in parts):
        raise Fault("INVALID_ARGUMENT", f"'{field_name}' must not contain parent traversal.", 2)
    return value


def _check_no_symlinks_within(project_root: Path, target: Path, error_code: str, exit_code: int) -> Path:
    """Verify every component from project_root to target is not a symlink and stays within project_root."""
    try:
        rel = target.relative_to(project_root)
    except ValueError:
        raise Fault(error_code, "Path escapes the project directory.", exit_code)

    current = project_root
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            raise Fault(error_code, "Symlinks are not allowed in project-relative paths.", exit_code)

    try:
        resolved = target.resolve()
        if not resolved.is_relative_to(project_root):
            raise Fault(error_code, "Path escapes the project directory.", exit_code)
    except (OSError, RuntimeError):
        raise Fault(error_code, "Path could not be resolved safely.", exit_code)
    return resolved


def _resolve_project_dir(project_root: Path, raw_path: Any) -> tuple[Path, str]:
    rel_str = _validate_rel_path_str(raw_path, "path", default=".")
    candidate = project_root if rel_str == "." else project_root / rel_str
    resolved = _check_no_symlinks_within(project_root, candidate, "INVALID_ARGUMENT", 2)
    if not resolved.is_dir():
        raise Fault("INVALID_ARGUMENT", "Gradle project directory does not exist.", 2)
    norm_rel = "." if resolved == project_root else resolved.relative_to(project_root).as_posix()
    return resolved, norm_rel


def _normalize_module(raw: Any) -> tuple[str, list[str]]:
    if raw is None:
        return ":app", ["app"]
    if not isinstance(raw, str):
        raise Fault("INVALID_ARGUMENT", "'module' must be a string.", 2)
    value = raw.strip()
    if not value:
        raise Fault("INVALID_ARGUMENT", "'module' must not be empty.", 2)
    if value.startswith("-"):
        raise Fault("INVALID_ARGUMENT", "'module' must not start with '-'.", 2)
    trimmed = value[1:] if value.startswith(":") else value
    if not trimmed:
        raise Fault("INVALID_ARGUMENT", "'module' must name a Gradle subproject.", 2)
    segments = trimmed.split(":")
    for seg in segments:
        if not _MODULE_SEGMENT_RE.match(seg):
            raise Fault("INVALID_ARGUMENT", "Invalid Gradle module name.", 2)
    return ":" + ":".join(segments), segments


def _normalize_flavor(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise Fault("INVALID_ARGUMENT", "'flavor' must be a string.", 2)
    value = raw.strip()
    if not value:
        raise Fault("INVALID_ARGUMENT", "'flavor' must not be empty.", 2)
    if not _FLAVOR_RE.match(value):
        raise Fault("INVALID_ARGUMENT", "Invalid Gradle flavor name.", 2)
    if value.lower().endswith("release"):
        raise Fault("INVALID_ARGUMENT", "Only Debug builds are permitted.", 2)
    return value


def _normalize_timeout(raw: Any) -> float:
    if raw is None:
        return DEFAULT_BUILD_TIMEOUT
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise Fault("INVALID_ARGUMENT", "'timeoutSeconds' must be a number.", 2)
    val = float(raw)
    if not math.isfinite(val) or val < MIN_BUILD_TIMEOUT or val > MAX_BUILD_TIMEOUT:
        raise Fault(
            "INVALID_ARGUMENT",
            f"'timeoutSeconds' must be between {int(MIN_BUILD_TIMEOUT)} and {int(MAX_BUILD_TIMEOUT)}.",
            2,
        )
    return val


def _terminate_process_group(proc: subprocess.Popen[Any]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=2.0)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


def _run_bounded(
    cmd: list[str],
    *,
    cwd: Optional[Path] = None,
    timeout: float,
    env: Optional[dict[str, str]] = None,
) -> tuple[int, str, str]:
    """Run a command with no shell, bounded timeout, and process-group cleanup."""
    with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            stdout=out_f,
            stderr=err_f,
            env=android_env() if env is None else env,
            start_new_session=True,
        )
        deadline = time.monotonic() + timeout
        try:
            while True:
                rc = proc.poll()
                if rc is not None:
                    break
                if time.monotonic() >= deadline:
                    _terminate_process_group(proc)
                    raise subprocess.TimeoutExpired(cmd, timeout)
                time.sleep(POLL_INTERVAL)
        except BaseException:
            if proc.poll() is None:
                _terminate_process_group(proc)
            raise

        out_f.seek(0)
        err_f.seek(0)
        stdout = out_f.read().decode("utf-8", errors="replace")
        stderr = err_f.read().decode("utf-8", errors="replace")
        return rc, stdout, stderr


def _sanitize_text(text: str, project_root: Optional[Path] = None) -> str:
    cleaned = text
    if project_root is not None:
        cleaned = cleaned.replace(str(project_root), "<project>")
    cleaned = _URL_RE.sub("<redacted-url>", cleaned)
    cleaned = _USERINFO_RE.sub("<redacted-credentials>@", cleaned)
    cleaned = _CRED_RE.sub("<redacted-secret>", cleaned)
    cleaned = _ABS_PATH_RE.sub("<path>", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > MAX_DIAG_CHARS:
        cleaned = cleaned[: MAX_DIAG_CHARS - 3].rstrip() + "..."
    return cleaned


def _summarize_gradle_failure(stdout: str, stderr: str, project_root: Path) -> str:
    combined = (stderr + "\n" + stdout).splitlines()
    picked: list[str] = []
    for line in combined:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(("FAILURE:", "* What went wrong:", "> ", "e: ", "error:")):
            picked.append(stripped)
            if len(picked) >= 3:
                break
    if not picked:
        for line in combined:
            stripped = line.strip()
            if stripped:
                picked.append(stripped)
                break
    if not picked:
        return "Gradle build failed."
    summary = _sanitize_text(" | ".join(picked), project_root)
    return summary or "Gradle build failed."


def _gradle_binary():
    on_path = shutil.which("gradle")
    if on_path:
        return on_path, "path"
    home = android_env().get("GRADLE_HOME")
    if home:
        candidate = Path(home).expanduser() / "bin/gradle"
        if candidate.is_absolute() and candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate), "GRADLE_HOME"
    return None, None


def _resolve_gradle_executable(project_root: Path, gradle_dir: Path) -> tuple[str, str]:
    """Prefer the executable project wrapper, followed by PATH and GRADLE_HOME."""
    wrapper = gradle_dir / "gradlew"
    if wrapper.exists() or wrapper.is_symlink():
        resolved_wrapper = _check_no_symlinks_within(project_root, wrapper, "GRADLE_UNAVAILABLE", 3)
        if resolved_wrapper.is_file() and os.access(resolved_wrapper, os.X_OK):
            return str(resolved_wrapper), "wrapper"
        raise Fault(
            "GRADLE_UNAVAILABLE",
            "Project gradlew exists but is not executable.",
            3,
        )

    gradle, origin = _gradle_binary()
    if gradle:
        return gradle, origin

    raise Fault(
        "GRADLE_UNAVAILABLE",
        "Gradle unavailable. Check the project wrapper, PATH and GRADLE_HOME.",
        3,
    )


def _probe_gradle_version(executable: str, cwd: Path) -> str:
    try:
        rc, stdout, _ = _run_bounded(
            [executable, "--version", "--no-daemon"],
            cwd=cwd,
            timeout=VERSION_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    if rc != 0:
        return "unknown"
    match = _GRADLE_VERSION_RE.search(stdout)
    return match.group(1) if match else "unknown"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle_f:
        while True:
            chunk = handle_f.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _candidate_apk_dirs(gradle_dir: Path, module_parts: list[str], flavor: Optional[str]) -> list[Path]:
    module_dir = gradle_dir.joinpath(*module_parts)
    apk_root = module_dir / "build" / "outputs" / "apk"
    if flavor is None:
        return [apk_root / "debug"]
    dirs = [apk_root / flavor / "debug"]
    lower = flavor.lower()
    if lower != flavor:
        dirs.append(apk_root / lower / "debug")
    return dirs


def _find_debug_apk(
    project_root: Path,
    gradle_dir: Path,
    module_parts: list[str],
    flavor: Optional[str],
    build_started_at: float,
) -> tuple[Path, str]:
    found_any = False
    fresh_candidates: list[tuple[float, str, Path]] = []

    for apk_dir in _candidate_apk_dirs(gradle_dir, module_parts, flavor):
        if not apk_dir.exists() and not apk_dir.is_symlink():
            continue
        _check_no_symlinks_within(project_root, apk_dir, "INVALID_ARTIFACT_PATH", 4)
        if not apk_dir.is_dir():
            continue
        for entry in sorted(apk_dir.iterdir()):
            if not entry.name.endswith(".apk"):
                continue
            lower_name = entry.name.lower()
            if "androidtest" in lower_name or lower_name.endswith("-unsigned.apk"):
                continue
            resolved_apk = _check_no_symlinks_within(project_root, entry, "INVALID_ARTIFACT_PATH", 4)
            if not resolved_apk.is_file():
                continue
            found_any = True
            stat = resolved_apk.stat()
            if stat.st_mtime >= build_started_at - STALE_MTIME_TOLERANCE:
                rel_posix = resolved_apk.relative_to(project_root).as_posix()
                fresh_candidates.append((stat.st_mtime, rel_posix, resolved_apk))

    if fresh_candidates:
        fresh_candidates.sort(key=lambda item: (-item[0], item[1]))
        _, rel_posix, apk_path = fresh_candidates[0]
        return apk_path, rel_posix

    if found_any:
        raise Fault("STALE_ARTIFACT", "Debug APK was not updated by this build.", 4)
    raise Fault("APK_NOT_FOUND", "Debug APK was not produced by this build.", 4)


def _handle_android_build(args: dict[str, Any], project_root: Path) -> dict[str, Any]:
    gradle_dir, rel_gradle_dir = _resolve_project_dir(project_root, args.get("path"))
    module_name, module_parts = _normalize_module(args.get("module"))
    flavor = _normalize_flavor(args.get("flavor"))
    offline = args.get("offline", False)
    if not isinstance(offline, bool):
        raise Fault("INVALID_ARGUMENT", "'offline' must be a boolean.", 2)
    timeout = _normalize_timeout(args.get("timeoutSeconds"))

    executable, gradle_source = _resolve_gradle_executable(project_root, gradle_dir)
    tool_version = _probe_gradle_version(executable, gradle_dir)

    if flavor is None:
        task = f"{module_name}:assembleDebug"
    else:
        flavor_cap = flavor[0].upper() + flavor[1:]
        task = f"{module_name}:assemble{flavor_cap}Debug"

    # The artifact check requires an APK produced by this invocation. Gradle
    # may otherwise leave a prior APK untouched after an UP-TO-DATE build.
    cmd = [executable, "--no-daemon", "--console=plain", "--warning-mode=none", "--rerun-tasks"]
    if offline:
        cmd.append("--offline")
    cmd.append(task)

    started_wall = time.time()
    started_mono = time.monotonic()
    try:
        rc, stdout, stderr = _run_bounded(cmd, cwd=gradle_dir, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise Fault(
            "GRADLE_TIMEOUT",
            f"Gradle build timed out after {int(timeout)}s.",
            4,
        )
    except OSError:
        raise Fault("GRADLE_UNAVAILABLE", "Gradle executable could not be started.", 3)

    duration_ms = int((time.monotonic() - started_mono) * 1000)
    if rc != 0:
        diag = _summarize_gradle_failure(stdout, stderr, project_root)
        raise Fault("GRADLE_BUILD_FAILED", diag, 4)

    apk_path, rel_apk_path = _find_debug_apk(
        project_root, gradle_dir, module_parts, flavor, started_wall
    )
    apk_size = apk_path.stat().st_size
    apk_sha256 = _sha256_file(apk_path)

    return {
        "status": "ok",
        "path": rel_gradle_dir,
        "module": module_name,
        "flavor": flavor,
        "buildType": "debug",
        "task": task,
        "offline": offline,
        "gradleSource": gradle_source,
        "toolVersion": tool_version,
        "apkPath": rel_apk_path,
        "apkSizeBytes": apk_size,
        "apkSha256": apk_sha256,
        "durationMs": duration_ms,
    }


def _probe_command_version(cmd: list[str], regex: re.Pattern[str]) -> Optional[str]:
    try:
        rc, stdout, stderr = _run_bounded(cmd, timeout=DOCTOR_CMD_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if rc != 0:
        return None
    combined = stdout + "\n" + stderr
    match = regex.search(combined)
    return match.group(1) if match else None


def _detect_android_sdk() -> tuple[Optional[Path], Optional[str]]:
    env = android_env()
    for env_key in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        raw = env.get(env_key, "").strip()
        if raw:
            candidate = Path(raw).expanduser()
            if candidate.is_dir():
                return candidate, env_key
    default_macos = Path.home() / "Library" / "Android" / "sdk"
    if default_macos.is_dir():
        return default_macos, "default_macos"
    return None, None


def _handle_android_doctor(args: dict[str, Any], project_root: Path) -> dict[str, Any]:
    gradle_dir, rel_gradle_dir = _resolve_project_dir(project_root, args.get("path"))

    wrapper = gradle_dir / "gradlew"
    wrapper_present = False
    wrapper_executable = False
    wrapper_version: Optional[str] = None
    if wrapper.exists() or wrapper.is_symlink():
        try:
            resolved_wrapper = _check_no_symlinks_within(project_root, wrapper, "INVALID_ARGUMENT", 2)
            wrapper_present = resolved_wrapper.is_file()
            wrapper_executable = wrapper_present and os.access(resolved_wrapper, os.X_OK)
            if wrapper_executable:
                wrapper_version = _probe_gradle_version(str(resolved_wrapper), gradle_dir)
        except Fault:
            wrapper_present = False
            wrapper_executable = False

    gradle_bin, _ = _gradle_binary()
    gradle_available = gradle_bin is not None
    gradle_version = (
        _probe_gradle_version(gradle_bin, gradle_dir) if gradle_bin is not None else None
    )

    java_home = android_env().get("JAVA_HOME", "").strip()
    java_bin: Optional[str] = None
    jdk_source: Optional[str] = None
    if java_home:
        candidate_java = Path(java_home) / "bin" / "java"
        if candidate_java.is_file() and os.access(candidate_java, os.X_OK):
            java_bin = str(candidate_java)
            jdk_source = "JAVA_HOME"
    if java_bin is None:
        found_java = shutil.which("java")
        if found_java:
            java_bin = found_java
            jdk_source = "path"
    jdk_version = _probe_command_version([java_bin, "-version"], _JAVA_VERSION_RE) if java_bin else None

    sdk_path, sdk_source = _detect_android_sdk()
    has_platform_tools = bool(sdk_path and (sdk_path / "platform-tools").is_dir())
    has_emulator_dir = bool(sdk_path and (sdk_path / "emulator").is_dir())
    has_build_tools = bool(sdk_path and (sdk_path / "build-tools").is_dir())

    adb_bin = shutil.which("adb")
    adb_source: Optional[str] = "path" if adb_bin else None
    if adb_bin is None and sdk_path is not None:
        sdk_adb = sdk_path / "platform-tools" / "adb"
        if sdk_adb.is_file() and os.access(sdk_adb, os.X_OK):
            adb_bin = str(sdk_adb)
            adb_source = "sdk"
    adb_version = _probe_command_version([adb_bin, "version"], _ADB_VERSION_RE) if adb_bin else None

    emu_bin = shutil.which("emulator")
    emu_source: Optional[str] = "path" if emu_bin else None
    if emu_bin is None and sdk_path is not None:
        sdk_emu = sdk_path / "emulator" / "emulator"
        if sdk_emu.is_file() and os.access(sdk_emu, os.X_OK):
            emu_bin = str(sdk_emu)
            emu_source = "sdk"

    # macOS ships /usr/bin/java as a launcher stub even without a JVM.
    selected_version = wrapper_version if wrapper_present else gradle_version
    ready_for_build = bool(selected_version and selected_version != "unknown" and jdk_version
                           and sdk_path and (sdk_path / "build-tools").is_dir())
    notes: list[str] = []
    if wrapper_present and not wrapper_executable:
        notes.append("Project gradlew is present but not executable; run chmod +x gradlew.")
    elif not wrapper_executable and not gradle_available:
        notes.append("No executable project wrapper or Gradle installation found.")
    if selected_version == "unknown":
        notes.append("Selected Gradle launcher did not report a version.")
    if not jdk_version:
        notes.append("JDK not found; set JAVA_HOME or install a JDK on PATH.")
    if sdk_path is None:
        notes.append("Android SDK not detected via ANDROID_HOME, ANDROID_SDK_ROOT, or default macOS location.")

    return {
        "status": "ok",
        "path": rel_gradle_dir,
        "readyForBuild": ready_for_build,
        "wrapper": {
            "present": wrapper_present,
            "executable": wrapper_executable,
            "version": wrapper_version,
        },
        "gradle": {
            "available": gradle_available,
            "version": gradle_version,
        },
        "jdk": {
            "available": bool(jdk_version),
            "source": jdk_source,
            "version": jdk_version,
        },
        "sdk": {
            "detected": sdk_path is not None,
            "source": sdk_source,
            "hasPlatformTools": has_platform_tools,
            "hasEmulator": has_emulator_dir,
            "hasBuildTools": has_build_tools,
        },
        "adb": {
            "available": adb_bin is not None,
            "source": adb_source,
            "version": adb_version,
        },
        "emulator": {
            "available": emu_bin is not None,
            "source": emu_source,
        },
        "notes": notes,
    }
