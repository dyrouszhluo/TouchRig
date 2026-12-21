"""Physical iOS device XCTest runner via xcodebuild and xcresulttool."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
from typing import Any, Dict, List, Optional, Tuple

from . import physical, pool
from .extension_api import Fault, tool

_DEFAULT_TIMEOUT = 600
_MAX_TIMEOUT = 7200
_XCRESULT_TIMEOUT = 60
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._+-]{0,255}$")
_ONLY_TESTING_RE = re.compile(
    r"^[A-Za-z0-9_][A-Za-z0-9_.-]*(/[A-Za-z0-9_][A-Za-z0-9_.-]*){0,2}$"
)
_UDID_RE = re.compile(r"^[0-9A-Fa-f-]{8,64}$")

TOOLS = [
    tool(
        "physical_test",
        "Run a preconfigured Xcode test plan on a validated paired developer-mode physical iOS device.",
        {
            "device": {"type": "string", "minLength": 1, "description": "CoreDevice UUID of the target physical iOS device."},
            "allowDevice": {"type": "boolean", "description": "Explicit opt-in required to run tests on a physical device."},
            "path": {"type": "string", "minLength": 1, "description": "Project-relative path to an .xcodeproj or .xcworkspace."},
            "scheme": {"type": "string", "minLength": 1, "description": "Xcode scheme name."},
            "testPlan": {"type": "string", "minLength": 1, "description": "Required preconfigured Xcode test plan name."},
            "onlyTesting": {"type": "string", "minLength": 1, "description": "Optional XCTest filter (Target[/Class[/method]])."},
            "timeoutSeconds": {"type": "integer", "minimum": 1, "maximum": _MAX_TIMEOUT, "description": "Optional timeout in seconds."},
        },
        required=("device", "allowDevice", "path", "scheme", "testPlan"),
    ),
]


def _validate_container(project: Path, path_arg: Any) -> Tuple[Path, str, str]:
    if not isinstance(path_arg, str) or not path_arg.strip() or "\x00" in path_arg:
        raise Fault("INVALID_PATH", "path must be a project-relative .xcodeproj or .xcworkspace.", 2)
    rel = Path(path_arg)
    if rel.is_absolute() or ".." in rel.parts:
        raise Fault("INVALID_PATH", "path must be relative without parent traversal.", 2)
    project_root = project.resolve()
    candidate = (project_root / rel).resolve()
    if not candidate.is_relative_to(project_root):
        raise Fault("INVALID_PATH", "path escapes the trusted project root.", 2)
    if not candidate.is_dir() or candidate.suffix not in (".xcodeproj", ".xcworkspace"):
        raise Fault("INVALID_PATH", "path must be an existing .xcodeproj or .xcworkspace directory.", 2)
    flag = "-workspace" if candidate.suffix == ".xcworkspace" else "-project"
    return candidate, flag, candidate.relative_to(project_root).as_posix()


def _validate_safe_name(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _SAFE_NAME_RE.fullmatch(value):
        raise Fault("INVALID_ARGUMENTS", f"{field} must be a safe non-empty identifier.", 2)
    return value


def _validate_only_testing(value: Any) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or not _ONLY_TESTING_RE.fullmatch(value):
        raise Fault("INVALID_ARGUMENTS", "onlyTesting must match Target[/Class[/method]].", 2)
    return value


def _validate_timeout(value: Any) -> int:
    if value is None:
        return _DEFAULT_TIMEOUT
    if type(value) is not int or value < 1 or value > _MAX_TIMEOUT:
        raise Fault(
            "INVALID_ARGUMENTS",
            f"timeoutSeconds must be an integer between 1 and {_MAX_TIMEOUT}.",
            2,
        )
    return value


def _resolve_device_udid(device_id: str) -> str:
    payload = physical._run_devicectl(["list", "devices"])
    raw_devices = payload.get("result", {}).get("devices", [])
    if not isinstance(raw_devices, list):
        raise Fault("DEVICECTL_INVALID_OUTPUT", "devicectl returned an unexpected devices list.", 4)

    target: Optional[Dict[str, Any]] = None
    for entry in raw_devices:
        if (
            isinstance(entry, dict)
            and isinstance(entry.get("identifier"), str)
            and entry["identifier"].lower() == device_id.lower()
        ):
            target = entry
            break

    if target is None or not physical._is_physical_ios_device(target):
        raise Fault("DEVICE_NOT_FOUND", "Target device is not an available physical iOS device.", 3)

    pairing = physical._get_nested(
        target, ("connectionProperties", "pairingState"), ("properties", "connection", "pairingState")
    )
    if str(pairing or "").lower() != "paired":
        raise Fault("DEVICE_NOT_PAIRED", "Target physical device is not paired.", 3)

    dev_mode = physical._get_nested(
        target, ("deviceProperties", "developerModeStatus"), ("properties", "device", "developerModeStatus")
    )
    if str(dev_mode or "").lower() != "enabled":
        raise Fault("DEVELOPER_MODE_DISABLED", "Developer Mode is not enabled on the target device.", 3)

    tunnel = physical._get_nested(
        target, ("connectionProperties", "tunnelState"), ("properties", "connection", "tunnelState")
    )
    if str(tunnel or "").lower() not in ("connected", "available"):
        raise Fault("DEVICE_UNAVAILABLE", "Target physical device is not currently available.", 3)

    udid = physical._get_nested(
        target, ("hardwareProperties", "udid"), ("properties", "hardware", "udid")
    )
    if not isinstance(udid, str) or not _UDID_RE.fullmatch(udid):
        raise Fault("DEVICE_UDID_UNAVAILABLE", "Could not resolve destination identifier for device.", 3)
    return udid


def _terminate_process_group(proc: subprocess.Popen) -> None:
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = None
    for sig, wait_s in ((signal.SIGTERM, 2.0), (signal.SIGKILL, 2.0)):
        if proc.poll() is not None:
            return
        try:
            if pgid is not None:
                os.killpg(pgid, sig)
            else:
                proc.send_signal(sig)
        except OSError:
            pass
        try:
            proc.wait(timeout=wait_s)
            return
        except subprocess.TimeoutExpired:
            continue


def _run_xcodebuild(argv: List[str], *, cwd: Path, timeout: int) -> int:
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except FileNotFoundError:
        raise Fault("TOOL_UNAVAILABLE", "Required host tool 'xcodebuild' is not available.", 3)
    except OSError:
        raise Fault("TOOL_UNAVAILABLE", "Failed to start 'xcodebuild'.", 3)

    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _terminate_process_group(proc)
        raise Fault("TEST_TIMEOUT", "xcodebuild test timed out.", 4)
    finally:
        if proc.poll() is None:
            _terminate_process_group(proc)


def _read_nonneg_int(data: Dict[str, Any], key: str, default: Optional[int] = None) -> int:
    if key not in data:
        if default is not None:
            return default
        raise Fault("XCRESULT_INVALID", f"Test summary is missing required count '{key}'.", 4)
    val = data[key]
    if type(val) is not int or val < 0:
        raise Fault("XCRESULT_INVALID", f"Test summary has invalid count for '{key}'.", 4)
    return val


def _parse_test_summary(xcresult_path: Path) -> Tuple[Dict[str, int], str]:
    proc = physical._run_command(
        ["xcrun", "xcresulttool", "get", "test-results", "summary", "--path", str(xcresult_path)],
        timeout=_XCRESULT_TIMEOUT,
    )
    if proc.returncode != 0:
        raise Fault("XCRESULT_FAILED", "xcresulttool could not read test results summary.", 4)
    try:
        summary = json.loads(proc.stdout or "")
    except ValueError:
        raise Fault("XCRESULT_INVALID", "xcresulttool did not return valid JSON.", 4)
    if not isinstance(summary, dict):
        raise Fault("XCRESULT_INVALID", "xcresulttool returned an unexpected summary object.", 4)

    passed = _read_nonneg_int(summary, "passedTests")
    failed = _read_nonneg_int(summary, "failedTests")
    skipped = _read_nonneg_int(summary, "skippedTests", 0)
    expected_failures = _read_nonneg_int(summary, "expectedFailures", 0)
    total = _read_nonneg_int(
        summary, "totalTestCount", passed + failed + skipped + expected_failures
    )

    counts = {
        "total": total,
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "expectedFailures": expected_failures,
    }
    result_str = str(summary.get("result") or "")
    canonical = json.dumps(
        {"counts": counts, "result": result_str}, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    result_hash = hashlib.sha256(canonical).hexdigest()

    if failed > 0 or result_str.lower() == "failed":
        raise Fault(
            "TESTS_FAILED",
            f"Physical device tests failed ({failed} failed, {passed} passed).",
            1,
        )
    if total == 0:
        raise Fault("NO_TESTS_RUN", "No tests were executed by the test plan.", 1)
    if passed == 0 and expected_failures == 0 and skipped > 0:
        raise Fault(
            "TESTS_SKIPPED_ONLY",
            "All tests were skipped; at least one test must execute.",
            1,
        )
    if passed + expected_failures == 0:
        raise Fault("NO_TESTS_RUN", "No tests executed.", 1)
    return counts, result_hash


def _handle_test(args: Dict[str, Any], project: Path, home: Path) -> Dict[str, Any]:
    physical._require_allow_device(args)
    device_id = physical._validate_device_id(args.get("device"))
    container_path, container_flag, rel_path = _validate_container(project, args.get("path"))
    scheme = _validate_safe_name(args.get("scheme"), "scheme")
    test_plan = _validate_safe_name(args.get("testPlan"), "testPlan")
    only_testing = _validate_only_testing(args.get("onlyTesting"))
    timeout = _validate_timeout(args.get("timeoutSeconds"))

    udid = _resolve_device_udid(device_id)
    job_id = "phys-" + secrets.token_hex(8)
    lease_ttl = max(pool.DEFAULT_TTL, min(timeout + 60, pool.MAX_TTL))

    with pool.leased(home, [f"physical:{device_id.lower()}"], job_id, ttl=lease_ttl):
        job_dir = home / "physical_tests" / job_id
        job_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        derived_data = job_dir / "DerivedData"
        xcresult = job_dir / "result.xcresult"

        argv = [
            "xcodebuild",
            container_flag,
            str(container_path),
            "-scheme",
            scheme,
            "-testPlan",
            test_plan,
            "-destination",
            f"platform=iOS,id={udid}",
            "-derivedDataPath",
            str(derived_data),
            "-resultBundlePath",
            str(xcresult),
        ]
        if only_testing is not None:
            argv.append(f"-only-testing:{only_testing}")
        argv.append("test")

        try:
            rc = _run_xcodebuild(argv, cwd=project.resolve(), timeout=timeout)
            if xcresult.exists():
                counts, result_hash = _parse_test_summary(xcresult)
            elif rc != 0:
                raise Fault("XCODEBUILD_FAILED", "xcodebuild test failed without a result bundle.", 4)
            else:
                raise Fault("XCRESULT_MISSING", "xcodebuild completed without producing a result bundle.", 4)
            if rc != 0:
                raise Fault("XCODEBUILD_FAILED", "xcodebuild exited with a non-zero status.", 4)
        finally:
            shutil.rmtree(derived_data, ignore_errors=True)

    return {
        "ok": True,
        "device": device_id,
        "path": rel_path,
        "scheme": scheme,
        "testPlan": test_plan,
        "jobId": job_id,
        "counts": counts,
        "resultHash": result_hash,
    }


def handle(name: str, args: Dict[str, Any], project: Path, home: Path) -> Dict[str, Any]:
    if not isinstance(args, dict):
        raise Fault("INVALID_ARGUMENTS", "Arguments must be a JSON object.", 2)
    if name == "physical_test":
        return _handle_test(args, project, home)
    raise Fault("UNKNOWN_TOOL", f"Unknown physical_tests tool: {name}.", 2)
