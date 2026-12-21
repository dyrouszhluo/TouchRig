"""Xcode project discovery and simulator build provider for AppLoop."""

from __future__ import annotations

import json
import os
import plistlib
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

DISCOVER_TIMEOUT = 30.0
BUILD_TIMEOUT = 600.0
POLL_INTERVAL = 0.1

_SCHEME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]*$")
_DIAG_FILE_RE = re.compile(r"^(.+?):(\d+)(?::\d+)?:\s*(?:fatal\s+)?error:\s*(.+)$")
_DIAG_XCODEBUILD_RE = re.compile(r"^xcodebuild:\s*error:\s*(.+)$")
_SKIP_DIRS = {".git", ".build", "build", "DerivedData", "node_modules", ".swiftpm"}


def _check_cancelled(cancelled: Optional[Callable[[], bool]]) -> None:
    if cancelled is not None and cancelled():
        raise InterruptedError("operation cancelled")


def _run_cancellable(
    cmd: list[str],
    *,
    cwd: Optional[Path] = None,
    timeout: float,
    cancelled: Optional[Callable[[], bool]] = None,
) -> tuple[int, str, str]:
    """Run a subprocess with timeout and cancellation support, avoiding pipe deadlocks."""
    _check_cancelled(cancelled)
    with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            stdout=out_f,
            stderr=err_f,
            start_new_session=True,
        )
        deadline = time.monotonic() + timeout
        try:
            while True:
                rc = proc.poll()
                if rc is not None:
                    break
                if cancelled is not None and cancelled():
                    _terminate_proc(proc)
                    raise InterruptedError("operation cancelled")
                if time.monotonic() >= deadline:
                    _terminate_proc(proc)
                    raise subprocess.TimeoutExpired(cmd, timeout)
                time.sleep(POLL_INTERVAL)
        except BaseException:
            if proc.poll() is None:
                _terminate_proc(proc)
            raise

        out_f.seek(0)
        err_f.seek(0)
        stdout = out_f.read().decode("utf-8", errors="replace")
        stderr = err_f.read().decode("utf-8", errors="replace")
        return rc, stdout, stderr


def _terminate_proc(proc: subprocess.Popen[Any]) -> None:
    try:
        proc.terminate()
    except OSError:
        pass
    try:
        proc.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass


def _within_root(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root)
    except (OSError, RuntimeError):
        return False


def _schemes_from_disk(container: Path, root: Path) -> Optional[list[str]]:
    schemes_dir = container / "xcshareddata" / "xcschemes"
    if not _within_root(schemes_dir, root):
        return None
    if not schemes_dir.is_dir():
        return []
    schemes = []
    for entry in sorted(schemes_dir.glob("*.xcscheme")):
        if not _within_root(entry, root):
            return None
        if entry.is_file():
            schemes.append(entry.stem)
    return schemes


def _schemes_from_xcodebuild(container: Path) -> list[str]:
    flag = "-workspace" if container.suffix == ".xcworkspace" else "-project"
    try:
        rc, stdout, _ = _run_cancellable(
            ["xcodebuild", "-list", "-json", flag, str(container)],
            timeout=DISCOVER_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if rc != 0:
        return []
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, dict):
        return []
    key = "workspace" if container.suffix == ".xcworkspace" else "project"
    section = data.get(key)
    if isinstance(section, dict):
        schemes = section.get("schemes")
        if isinstance(schemes, list):
            return sorted(str(s) for s in schemes if isinstance(s, str) and s)
    return []


def _containers(root: Path) -> Iterator[Path]:
    for dirpath, dirnames, _ in os.walk(root):
        current = Path(dirpath)
        found_containers: list[Path] = []
        kept_dirs: list[str] = []
        for name in sorted(dirnames):
            if name in _SKIP_DIRS or name.startswith("."):
                continue
            if name.endswith(".xcodeproj") or name.endswith(".xcworkspace"):
                found_containers.append(current / name)
            else:
                kept_dirs.append(name)
        dirnames[:] = kept_dirs

        for container in found_containers:
            if not _within_root(container, root):
                continue
            metadata = "contents.xcworkspacedata" if container.suffix == ".xcworkspace" else "project.pbxproj"
            if not _within_root(container / metadata, root):
                continue
            yield container


def has_xcode_container(project: Path) -> bool:
    """Check for a contained Xcode project or workspace using only the filesystem."""
    return next(_containers(Path(project).resolve()), None) is not None


def discover(project: Path) -> list[dict[str, str]]:
    """Discover Xcode projects/workspaces and their schemes relative to project root."""
    root = Path(project).resolve()
    results: list[dict[str, str]] = []
    for container in _containers(root):
        rel_path = container.relative_to(root).as_posix()
        schemes = _schemes_from_disk(container, root)
        if schemes is None:
            continue
        if not schemes:
            schemes = _schemes_from_xcodebuild(container)
        if not schemes and container.suffix == ".xcodeproj":
            schemes = [container.stem]
        for scheme in schemes:
            results.append({"path": rel_path, "scheme": scheme})

    results.sort(key=lambda item: (item["path"], item["scheme"]))
    return results


def _validate_target_path(project_root: Path, rel_path: str) -> Path:
    if not isinstance(rel_path, str) or not rel_path.strip() or "\x00" in rel_path:
        raise ValueError("invalid project path")
    candidate = (project_root / rel_path).resolve()
    try:
        candidate.relative_to(project_root)
    except ValueError as exc:
        raise ValueError("project path escapes project root") from exc
    if candidate.suffix not in (".xcodeproj", ".xcworkspace"):
        raise ValueError("project path must be .xcodeproj or .xcworkspace")
    if not candidate.exists():
        raise ValueError(f"project path not found: {rel_path}")
    return candidate


def _validate_scheme(scheme: str) -> str:
    if not isinstance(scheme, str) or not _SCHEME_RE.match(scheme):
        raise ValueError(f"invalid scheme name: {scheme!r}")
    return scheme


def failure_exit_code(result: dict[str, Any]) -> int:
    """Map tool failures into the AppLoop protocol, retaining the native code separately."""
    code = result.get("exitCode")
    if "processExitCode" in result or type(code) is not int or code not in (2, 3, 4):
        return 4
    return code


def _parse_diagnostics(output: str) -> list[dict[str, Any]]:
    diagnostics: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str]] = set()
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = _DIAG_FILE_RE.match(line)
        if m:
            entry = (m.group(1), int(m.group(2)), m.group(3).strip())
            if entry not in seen:
                seen.add(entry)
                diagnostics.append({"file": entry[0], "line": entry[1], "message": entry[2]})
            continue
        m2 = _DIAG_XCODEBUILD_RE.match(line)
        if m2:
            entry = ("", 0, m2.group(1).strip())
            if entry not in seen:
                seen.add(entry)
                diagnostics.append({"file": entry[0], "line": entry[1], "message": entry[2]})
    return diagnostics


def _find_built_app(derived: Path, scheme: str) -> Optional[Path]:
    products = derived / "Build" / "Products" / "Debug-iphonesimulator"
    if not products.is_dir():
        return None
    preferred = products / f"{scheme}.app"
    if preferred.is_dir():
        return preferred.resolve()
    apps = sorted(p for p in products.iterdir() if p.is_dir() and p.suffix == ".app")
    return apps[0].resolve() if apps else None


def _read_bundle_id(app_path: Path) -> Optional[str]:
    plist_path = app_path / "Info.plist"
    if not plist_path.is_file():
        return None
    try:
        with plist_path.open("rb") as f:
            data = plistlib.load(f)
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None
    bundle_id = data.get("CFBundleIdentifier")
    return str(bundle_id) if isinstance(bundle_id, str) and bundle_id else None


def build(
    project: Path,
    path: str,
    scheme: str,
    derived: Path,
    variant: str = "fixed",
    cancelled: Optional[Callable[[], bool]] = None,
    *,
    timeout: float = BUILD_TIMEOUT,
) -> dict[str, Any]:
    """Build an iOS Simulator app bundle via xcodebuild."""
    _check_cancelled(cancelled)

    project_root = Path(project).resolve()
    derived_path = Path(derived).resolve()

    if variant not in ("fixed", "buggy"):
        return {
            "ok": False,
            "app": None,
            "bundleId": None,
            "diagnostics": [{"file": "", "line": 0, "message": f"invalid variant: {variant}"}],
            "exitCode": 2,
        }

    try:
        target = _validate_target_path(project_root, path)
        valid_scheme = _validate_scheme(scheme)
    except ValueError as exc:
        return {
            "ok": False,
            "app": None,
            "bundleId": None,
            "diagnostics": [{"file": "", "line": 0, "message": str(exc)}],
            "exitCode": 2,
        }

    try:
        from .conditions import simulator_bridge_flags
        from .extension_api import Fault
    except ImportError:
        bridge_flags: list[str] = []
    else:
        try:
            bridge_flags = simulator_bridge_flags(
                project_root,
                configuration="Debug",
                sdk="iphonesimulator",
            )
        except Fault as exc:
            return {
                "ok": False,
                "app": None,
                "bundleId": None,
                "diagnostics": [{"file": "apploop/simulator.json", "line": 0, "message": exc.message}],
                "exitCode": exc.exit_code,
            }

    flag = "-workspace" if target.suffix == ".xcworkspace" else "-project"
    cmd = [
        "xcodebuild",
        flag,
        str(target),
        "-scheme",
        valid_scheme,
        "-configuration",
        "Debug",
        "-sdk",
        "iphonesimulator",
        "-destination",
        "generic/platform=iOS Simulator",
        "-derivedDataPath",
        str(derived_path),
        "CODE_SIGNING_ALLOWED=NO",
        # The worker matches the launched image before deleting DerivedData.
        "DEBUG_INFORMATION_FORMAT=dwarf-with-dsym",
    ]
    if variant == "buggy":
        cmd.append("SWIFT_ACTIVE_COMPILATION_CONDITIONS=APPLOOP_BUGGY")
    cmd.extend(bridge_flags)

    try:
        rc, stdout, stderr = _run_cancellable(
            cmd,
            cwd=project_root,
            timeout=timeout,
            cancelled=cancelled,
        )
    except InterruptedError:
        raise
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "app": None,
            "bundleId": None,
            "diagnostics": [{"file": "", "line": 0, "message": f"xcodebuild timed out after {timeout}s"}],
            "exitCode": 4,
        }
    except OSError as exc:
        return {
            "ok": False,
            "app": None,
            "bundleId": None,
            "diagnostics": [{"file": "", "line": 0, "message": f"failed to invoke xcodebuild: {exc}"}],
            "exitCode": 3,
        }

    diagnostics = _parse_diagnostics(f"{stdout}\n{stderr}")
    if rc != 0:
        return {
            "ok": False,
            "app": None,
            "bundleId": None,
            "diagnostics": diagnostics,
            "exitCode": rc,
            "processExitCode": rc,
        }

    app_path = _find_built_app(derived_path, valid_scheme)
    if app_path is None:
        diagnostics.append({"file": "", "line": 0, "message": "built .app bundle not found in DerivedData"})
        return {
            "ok": False,
            "app": None,
            "bundleId": None,
            "diagnostics": diagnostics,
            "exitCode": 4,
        }

    bundle_id = _read_bundle_id(app_path)
    if not bundle_id:
        diagnostics.append({"file": str(app_path / "Info.plist"), "line": 0, "message": "CFBundleIdentifier missing"})
        return {
            "ok": False,
            "app": str(app_path),
            "bundleId": None,
            "diagnostics": diagnostics,
            "exitCode": 4,
        }

    return {
        "ok": True,
        "app": str(app_path),
        "bundleId": bundle_id,
        "diagnostics": diagnostics,
        "exitCode": 0,
    }
