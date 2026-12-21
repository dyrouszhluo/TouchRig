"""Physical iOS device backend via xcrun devicectl."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from .extension_api import Fault, tool

_UUID_RE = re.compile(
    r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$"
)
_BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{1,254}$")
_STATE_FILENAME = "physical_state.json"
_DEFAULT_TIMEOUT = 60

TOOLS = [
    tool(
        "physical_devices",
        "Discover physical iOS devices known to CoreDevice (read-only, simulators filtered out).",
        {},
        required=(),
    ),
    tool(
        "physical_install",
        "Install a signed iPhoneOS .app bundle from the trusted project onto a physical iOS device.",
        {
            "device": {
                "type": "string",
                "description": "CoreDevice UUID identifier of the target physical iOS device.",
                "minLength": 1,
            },
            "app": {
                "type": "string",
                "description": "Project-relative path to a signed iPhoneOS .app bundle.",
                "minLength": 1,
            },
            "allowDevice": {
                "type": "boolean",
                "description": "Explicit opt-in required to perform actions on a physical device.",
            },
        },
        required=("device", "app", "allowDevice"),
    ),
    tool(
        "physical_start",
        "Launch an installed app on a physical iOS device and record AppLoop PID ownership.",
        {
            "device": {
                "type": "string",
                "description": "CoreDevice UUID identifier of the target physical iOS device.",
                "minLength": 1,
            },
            "bundleId": {
                "type": "string",
                "description": "Bundle identifier of the app to launch.",
                "minLength": 1,
            },
            "allowDevice": {
                "type": "boolean",
                "description": "Explicit opt-in required to perform actions on a physical device.",
            },
        },
        required=("device", "bundleId", "allowDevice"),
    ),
    tool(
        "physical_stop",
        "Terminate a running process on a physical iOS device only if started and still owned by AppLoop for this project.",
        {
            "device": {
                "type": "string",
                "description": "CoreDevice UUID identifier of the target physical iOS device.",
                "minLength": 1,
            },
            "pid": {
                "type": "integer",
                "description": "Process identifier previously started by AppLoop.",
                "minimum": 1,
            },
            "allowDevice": {
                "type": "boolean",
                "description": "Explicit opt-in required to perform actions on a physical device.",
            },
        },
        required=("device", "pid", "allowDevice"),
    ),
    tool(
        "physical_status",
        "Inspect installation and AppLoop-owned process status for an app on a physical iOS device.",
        {
            "device": {
                "type": "string",
                "description": "CoreDevice UUID identifier of the target physical iOS device.",
                "minLength": 1,
            },
            "bundleId": {
                "type": "string",
                "description": "Bundle identifier of the app to inspect.",
                "minLength": 1,
            },
            "allowDevice": {
                "type": "boolean",
                "description": "Explicit opt-in required to perform actions on a physical device.",
            },
        },
        required=("device", "bundleId", "allowDevice"),
    ),
]


def _run_command(
    argv: List[str], *, timeout: int = _DEFAULT_TIMEOUT
) -> subprocess.CompletedProcess:
    """Execute a subprocess with an explicit argument list (never shell=True)."""
    try:
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        raise Fault(
            "TOOL_UNAVAILABLE",
            f"Required host tool '{argv[0]}' is not available.",
            3,
        )
    except subprocess.TimeoutExpired:
        raise Fault(
            "COMMAND_TIMEOUT",
            f"Host tool '{argv[0]}' timed out.",
            4,
        )
    except OSError:
        raise Fault(
            "TOOL_UNAVAILABLE",
            f"Failed to execute required host tool '{argv[0]}'.",
            3,
        )


def _run_devicectl(
    subcommand: List[str], *, timeout: int = _DEFAULT_TIMEOUT
) -> Dict[str, Any]:
    """Run `xcrun devicectl` capturing structured JSON output via a temporary file."""
    with tempfile.TemporaryDirectory(prefix="apploop-devicectl-") as tmp:
        out_path = os.path.join(tmp, "out.json")
        argv = [
            "xcrun",
            "devicectl",
            "--quiet",
            "--json-output",
            out_path,
        ] + subcommand
        proc = _run_command(argv, timeout=timeout)

        payload: Optional[Dict[str, Any]] = None
        if os.path.isfile(out_path):
            try:
                with open(out_path, "r", encoding="utf-8") as handle:
                    parsed = json.load(handle)
                if isinstance(parsed, dict):
                    payload = parsed
            except (OSError, ValueError):
                payload = None

        if payload is None and proc.stdout:
            try:
                parsed = json.loads(proc.stdout)
                if isinstance(parsed, dict):
                    payload = parsed
            except ValueError:
                payload = None

        if proc.returncode != 0 or (
            payload is not None and payload.get("info", {}).get("outcome") == "failed"
        ):
            code, exit_code = _classify_devicectl_error(payload, proc.returncode)
            raise Fault(code, _safe_devicectl_message(code), exit_code)

        if payload is None:
            raise Fault(
                "DEVICECTL_INVALID_OUTPUT",
                "devicectl did not return valid JSON output.",
                4,
            )
        return payload


def _classify_devicectl_error(
    payload: Optional[Dict[str, Any]], returncode: int
) -> Tuple[str, int]:
    """Map devicectl error envelopes to sanitized Fault codes and exit codes."""
    if payload and isinstance(payload.get("error"), dict):
        err = payload["error"]
        domain = str(err.get("domain") or "")
        code = err.get("code")
        sig = str(payload.get("errorSignature") or "")
        if (
            "CoreDeviceService" in sig
            or (domain == "com.apple.coredevice.devicectl" and code == 2)
            or "com.apple.Mercury.error" in sig
        ):
            return "COREDEVICE_UNAVAILABLE", 3
        if code == 10014:
            return "PROCESS_NOT_RUNNING", 4
        if code == 10015:
            return "TERMINATE_TIMEOUT", 4
    if returncode == 127:
        return "DEVICECTL_UNAVAILABLE", 3
    return "DEVICECTL_FAILED", 4


def _safe_devicectl_message(code: str) -> str:
    messages = {
        "COREDEVICE_UNAVAILABLE": "CoreDeviceService is unavailable on this host.",
        "DEVICECTL_UNAVAILABLE": "xcrun devicectl is unavailable on this host.",
        "PROCESS_NOT_RUNNING": "Target process is not running on the device.",
        "TERMINATE_TIMEOUT": "Timed out waiting for the target process to terminate.",
        "DEVICECTL_FAILED": "devicectl command failed.",
    }
    return messages.get(code, "devicectl command failed.")


def _require_allow_device(args: Dict[str, Any]) -> None:
    if args.get("allowDevice") is not True:
        raise Fault(
            "DEVICE_NOT_ALLOWED",
            "Explicit allowDevice=true is required for physical device actions.",
            2,
        )


def _validate_device_id(value: Any) -> str:
    if not isinstance(value, str) or not _UUID_RE.match(value):
        raise Fault(
            "INVALID_DEVICE",
            "device must be a valid CoreDevice UUID identifier.",
            2,
        )
    return value


def _validate_bundle_id(value: Any) -> str:
    if (
        not isinstance(value, str)
        or not _BUNDLE_ID_RE.match(value)
        or "." not in value
        or ".." in value
    ):
        raise Fault(
            "INVALID_BUNDLE_ID",
            "bundleId must be a valid reverse-DNS bundle identifier.",
            2,
        )
    return value


def _validate_pid(value: Any) -> int:
    if type(value) is not int or value <= 0:
        raise Fault("INVALID_PID", "pid must be a positive integer.", 2)
    return value


def _get_nested(entry: Dict[str, Any], *paths: Tuple[str, ...]) -> Any:
    for path in paths:
        cur: Any = entry
        for key in path:
            if isinstance(cur, dict) and key in cur:
                cur = cur[key]
            else:
                cur = None
                break
        if cur is not None:
            return cur
    return None


def _is_physical_ios_device(entry: Dict[str, Any]) -> bool:
    reality = _get_nested(
        entry,
        ("hardwareProperties", "reality"),
        ("properties", "hardware", "reality"),
    )
    if reality is not None and str(reality).lower() != "physical":
        return False

    if entry.get("isSimulator") is True:
        return False

    platform = _get_nested(
        entry,
        ("hardwareProperties", "platform"),
        ("properties", "hardware", "platform"),
    )
    if platform is None:
        return False
    platform_lower = str(platform).lower()
    if "simulator" in platform_lower:
        return False
    return platform_lower in ("ios", "ipados", "iphoneos")


def _sanitize_device(entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    identifier = entry.get("identifier")
    if not isinstance(identifier, str) or not _UUID_RE.match(identifier):
        return None
    if not _is_physical_ios_device(entry):
        return None

    platform = _get_nested(
        entry,
        ("hardwareProperties", "platform"),
        ("properties", "hardware", "platform"),
    )
    product_type = _get_nested(
        entry,
        ("hardwareProperties", "productType"),
        ("properties", "hardware", "productType"),
    )
    os_version = _get_nested(
        entry,
        ("deviceProperties", "osVersionNumber"),
        ("properties", "device", "osVersionNumber"),
    )
    dev_mode = _get_nested(
        entry,
        ("deviceProperties", "developerModeStatus"),
        ("properties", "device", "developerModeStatus"),
    )
    pairing_state = _get_nested(
        entry,
        ("connectionProperties", "pairingState"),
        ("properties", "connection", "pairingState"),
    )
    tunnel_state = _get_nested(
        entry,
        ("connectionProperties", "tunnelState"),
        ("properties", "connection", "tunnelState"),
    )

    state = str(tunnel_state) if tunnel_state else "unknown"
    return {
        "device": identifier,
        "platform": str(platform) if platform else "iOS",
        "productType": str(product_type) if product_type else "unknown",
        "osVersion": str(os_version) if os_version else "unknown",
        "paired": str(pairing_state).lower() == "paired",
        "developerMode": str(dev_mode) if dev_mode else "unknown",
        "state": state,
    }


def _discover_physical_devices() -> List[Dict[str, Any]]:
    payload = _run_devicectl(["list", "devices"])
    raw_devices = payload.get("result", {}).get("devices", [])
    if not isinstance(raw_devices, list):
        raise Fault(
            "DEVICECTL_INVALID_OUTPUT",
            "devicectl returned an unexpected devices structure.",
            4,
        )
    devices: List[Dict[str, Any]] = []
    for entry in raw_devices:
        if isinstance(entry, dict):
            sanitized = _sanitize_device(entry)
            if sanitized is not None:
                devices.append(sanitized)
    return devices


def _ensure_physical_device(device_id: str) -> Dict[str, Any]:
    for dev in _discover_physical_devices():
        if dev["device"].lower() == device_id.lower():
            return dev
    raise Fault(
        "DEVICE_NOT_FOUND",
        "Target device is not an available physical iOS device.",
        3,
    )


def _validate_app_bundle(project: Path, app_arg: Any) -> Tuple[Path, str, str]:
    """Validate that `app_arg` is a signed iPhoneOS .app bundle inside `project`.

    Returns (resolved_app_path, normalized_relative_path, bundle_id).
    """
    if not isinstance(app_arg, str) or not app_arg.strip() or "\x00" in app_arg:
        raise Fault(
            "INVALID_APP_PATH",
            "app must be a non-empty relative path inside the project.",
            2,
        )
    rel = Path(app_arg)
    if rel.is_absolute() or ".." in rel.parts:
        raise Fault(
            "INVALID_APP_PATH",
            "app must be a relative path inside the project without parent traversal.",
            2,
        )

    project_root = project.resolve()
    candidate = (project_root / rel).resolve()
    try:
        if not candidate.is_relative_to(project_root):
            raise Fault(
                "INVALID_APP_PATH",
                "app path escapes the trusted project root.",
                2,
            )
    except ValueError:
        raise Fault(
            "INVALID_APP_PATH",
            "app path escapes the trusted project root.",
            2,
        )

    if not candidate.is_dir() or candidate.suffix != ".app":
        raise Fault(
            "INVALID_APP_BUNDLE",
            "app must be an existing .app bundle directory inside the project.",
            2,
        )

    info_plist = candidate / "Info.plist"
    if not info_plist.is_file():
        raise Fault(
            "INVALID_APP_BUNDLE",
            "App bundle is missing Info.plist.",
            2,
        )
    try:
        with open(info_plist, "rb") as handle:
            plist = plistlib.load(handle)
    except (OSError, plistlib.InvalidFileException, ValueError):
        raise Fault(
            "INVALID_APP_BUNDLE",
            "App bundle Info.plist could not be parsed.",
            2,
        )
    if not isinstance(plist, dict):
        raise Fault("INVALID_APP_BUNDLE", "Invalid Info.plist structure.", 2)

    bundle_id = plist.get("CFBundleIdentifier")
    executable_name = plist.get("CFBundleExecutable")
    if not isinstance(bundle_id, str) or not _BUNDLE_ID_RE.match(bundle_id):
        raise Fault(
            "INVALID_APP_BUNDLE",
            "App bundle Info.plist is missing a valid CFBundleIdentifier.",
            2,
        )
    if (
        not isinstance(executable_name, str)
        or not executable_name
        or "/" in executable_name
        or "\\" in executable_name
        or executable_name in (".", "..")
    ):
        raise Fault(
            "INVALID_APP_BUNDLE",
            "App bundle Info.plist is missing a valid CFBundleExecutable.",
            2,
        )

    dt_platform = plist.get("DTPlatformName")
    supported = plist.get("CFBundleSupportedPlatforms")
    if dt_platform is not None:
        if str(dt_platform).lower() != "iphoneos":
            raise Fault(
                "INVALID_APP_PLATFORM",
                "App bundle is not built for iPhoneOS.",
                2,
            )
    elif isinstance(supported, list):
        supported_lower = [str(p).lower() for p in supported]
        if "iphoneos" not in supported_lower or any(
            "simulator" in p for p in supported_lower
        ):
            raise Fault(
                "INVALID_APP_PLATFORM",
                "App bundle does not target iPhoneOS.",
                2,
            )
    else:
        raise Fault(
            "INVALID_APP_PLATFORM",
            "App bundle Info.plist does not declare iPhoneOS platform metadata.",
            2,
        )

    exec_path = (candidate / executable_name).resolve()
    if not exec_path.is_relative_to(candidate) or not exec_path.is_file():
        raise Fault(
            "INVALID_APP_BUNDLE",
            "App bundle executable is missing or outside the bundle.",
            2,
        )

    _verify_executable_platform(exec_path)
    _verify_code_signature(candidate)

    rel_norm = candidate.relative_to(project_root).as_posix()
    return candidate, rel_norm, bundle_id


def _verify_executable_platform(exec_path: Path) -> None:
    """Verify the Mach-O executable targets iOS (not simulator or macOS)."""
    proc = _run_command(["xcrun", "vtool", "-show-build", str(exec_path)])
    if proc.returncode != 0:
        raise Fault(
            "INVALID_APP_PLATFORM",
            "Could not verify executable build platform.",
            4,
        )
    output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    platforms = re.findall(r"platform\s+([A-Za-z0-9_]+)", output)
    if not platforms:
        raise Fault(
            "INVALID_APP_PLATFORM",
            "Executable does not declare an iOS build platform.",
            4,
        )
    upper = {p.upper() for p in platforms}
    if "IOS" not in upper or any("SIMULATOR" in p or p == "MACOS" for p in upper):
        raise Fault(
            "INVALID_APP_PLATFORM",
            "Executable binary is not built for physical iOS.",
            4,
        )


def _verify_code_signature(app_path: Path) -> None:
    """Verify the .app bundle has a valid non-adhoc code signature."""
    verify = _run_command(["codesign", "--verify", "--deep", "--strict", str(app_path)])
    if verify.returncode != 0:
        raise Fault(
            "INVALID_SIGNATURE",
            "App bundle failed strict code signature verification.",
            4,
        )
    details = _run_command(["codesign", "-dv", str(app_path)])
    if details.returncode != 0:
        raise Fault(
            "INVALID_SIGNATURE",
            "Could not inspect app bundle code signature.",
            4,
        )
    combined = (details.stdout or "") + "\n" + (details.stderr or "")
    if "Signature=adhoc" in combined or "Authority=" not in combined:
        raise Fault(
            "INVALID_SIGNATURE",
            "App bundle must be signed with a valid Apple signing authority (not ad-hoc).",
            4,
        )


def _state_path(home: Path) -> Path:
    return home / _STATE_FILENAME


def _load_state(home: Path) -> Dict[str, Any]:
    path = _state_path(home)
    if not path.is_file():
        return {"processes": []}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict) and isinstance(data.get("processes"), list):
            return data
    except (OSError, ValueError):
        pass
    return {"processes": []}


def _save_state(home: Path, state: Dict[str, Any]) -> None:
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = _state_path(home)
    fd, tmp_name = tempfile.mkstemp(prefix=".physical-state-", dir=str(home))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _hash_executable(executable: Optional[str]) -> Optional[str]:
    if not executable or not isinstance(executable, str):
        return None
    return hashlib.sha256(executable.encode("utf-8")).hexdigest()


def _executable_basename(executable: Optional[str]) -> Optional[str]:
    if not executable or not isinstance(executable, str):
        return None
    parsed = urlparse(executable)
    raw = parsed.path if parsed.scheme else executable
    name = os.path.basename(raw.rstrip("/"))
    return name or None


def _list_device_processes(device_id: str) -> List[Dict[str, Any]]:
    payload = _run_devicectl(["device", "info", "processes", "--device", device_id])
    procs = payload.get("result", {}).get("runningProcesses", [])
    if not isinstance(procs, list):
        raise Fault(
            "DEVICECTL_INVALID_OUTPUT",
            "devicectl returned an unexpected process list.",
            4,
        )
    return [p for p in procs if isinstance(p, dict)]


def _process_matches_record(proc: Dict[str, Any], record: Dict[str, Any]) -> bool:
    """Fail-closed check that a live process still matches the AppLoop-started record."""
    live_exec = proc.get("executable")
    rec_hash = record.get("executableHash")
    rec_name = record.get("executableName")
    if not live_exec or not isinstance(live_exec, str):
        return False
    if rec_hash and _hash_executable(live_exec) == rec_hash:
        return True
    if rec_name and _executable_basename(live_exec) == rec_name:
        return True
    return False


def _handle_devices() -> Dict[str, Any]:
    devices = _discover_physical_devices()
    return {"ok": True, "devices": devices}


def _handle_install(args: Dict[str, Any], project: Path) -> Dict[str, Any]:
    _require_allow_device(args)
    device_id = _validate_device_id(args.get("device"))
    app_path, rel_app, bundle_id = _validate_app_bundle(project, args.get("app"))
    _ensure_physical_device(device_id)

    _run_devicectl(
        ["device", "install", "app", "--device", device_id, str(app_path)]
    )
    return {
        "ok": True,
        "device": device_id,
        "app": rel_app,
        "bundleId": bundle_id,
        "installed": True,
    }


def _handle_start(args: Dict[str, Any], home: Path) -> Dict[str, Any]:
    _require_allow_device(args)
    device_id = _validate_device_id(args.get("device"))
    bundle_id = _validate_bundle_id(args.get("bundleId"))
    _ensure_physical_device(device_id)

    payload = _run_devicectl(
        ["device", "process", "launch", "--device", device_id, bundle_id]
    )
    proc_info = payload.get("result", {}).get("process", {})
    pid = proc_info.get("processIdentifier") if isinstance(proc_info, dict) else None
    if type(pid) is not int or pid <= 0:
        raise Fault(
            "LAUNCH_FAILED",
            "devicectl did not return a valid process identifier after launch.",
            4,
        )

    executable = proc_info.get("executable") if isinstance(proc_info, dict) else None
    exec_hash = _hash_executable(executable)
    exec_name = _executable_basename(executable)

    state = _load_state(home)
    processes = [
        rec
        for rec in state["processes"]
        if not (
            isinstance(rec, dict)
            and rec.get("device") == device_id
            and rec.get("pid") == pid
        )
    ]
    processes.append(
        {
            "device": device_id,
            "pid": pid,
            "bundleId": bundle_id,
            "executableHash": exec_hash,
            "executableName": exec_name,
            "startedAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "ownedBy": "apploop",
        }
    )
    state["processes"] = processes
    _save_state(home, state)

    return {
        "ok": True,
        "device": device_id,
        "bundleId": bundle_id,
        "pid": pid,
        "running": True,
    }


def _handle_stop(args: Dict[str, Any], home: Path) -> Dict[str, Any]:
    _require_allow_device(args)
    device_id = _validate_device_id(args.get("device"))
    pid = _validate_pid(args.get("pid"))

    state = _load_state(home)
    record: Optional[Dict[str, Any]] = None
    for rec in state["processes"]:
        if (
            isinstance(rec, dict)
            and rec.get("device") == device_id
            and rec.get("pid") == pid
            and rec.get("ownedBy") == "apploop"
        ):
            record = rec
            break

    if record is None:
        raise Fault(
            "PID_NOT_OWNED",
            "Refusing to stop a process not started by AppLoop for this project.",
            4,
        )

    _ensure_physical_device(device_id)
    live_processes = _list_device_processes(device_id)
    live_match: Optional[Dict[str, Any]] = None
    for proc in live_processes:
        if proc.get("processIdentifier") == pid:
            live_match = proc
            break

    if live_match is None:
        state["processes"] = [
            rec for rec in state["processes"] if rec is not record
        ]
        _save_state(home, state)
        raise Fault(
            "PROCESS_NOT_RUNNING",
            "Tracked process is no longer running on the device.",
            4,
        )

    if not _process_matches_record(live_match, record):
        raise Fault(
            "PID_OWNERSHIP_MISMATCH",
            "Process identity no longer matches the AppLoop-started process; refusing to terminate.",
            4,
        )

    _run_devicectl(
        [
            "device",
            "process",
            "terminate",
            "--device",
            device_id,
            "--pid",
            str(pid),
            "--wait",
            "--wait-timeout",
            "10",
        ]
    )

    state["processes"] = [rec for rec in state["processes"] if rec is not record]
    _save_state(home, state)

    return {
        "ok": True,
        "device": device_id,
        "pid": pid,
        "stopped": True,
    }


def _handle_status(args: Dict[str, Any], home: Path) -> Dict[str, Any]:
    _require_allow_device(args)
    device_id = _validate_device_id(args.get("device"))
    bundle_id = _validate_bundle_id(args.get("bundleId"))
    _ensure_physical_device(device_id)

    apps_payload = _run_devicectl(
        [
            "device",
            "info",
            "apps",
            "--device",
            device_id,
            "--bundle-id",
            bundle_id,
        ]
    )
    apps = apps_payload.get("result", {}).get("apps", [])
    installed = any(
        isinstance(a, dict) and a.get("bundleIdentifier") == bundle_id
        for a in (apps if isinstance(apps, list) else [])
    )

    live_processes = _list_device_processes(device_id)
    live_by_pid = {
        p["processIdentifier"]: p
        for p in live_processes
        if isinstance(p.get("processIdentifier"), int)
    }

    state = _load_state(home)
    owned_pids: List[int] = []
    for rec in state["processes"]:
        if (
            isinstance(rec, dict)
            and rec.get("device") == device_id
            and rec.get("bundleId") == bundle_id
            and rec.get("ownedBy") == "apploop"
        ):
            pid = rec.get("pid")
            if isinstance(pid, int) and pid in live_by_pid:
                if _process_matches_record(live_by_pid[pid], rec):
                    owned_pids.append(pid)

    return {
        "ok": True,
        "device": device_id,
        "bundleId": bundle_id,
        "installed": installed,
        "running": len(owned_pids) > 0,
        "ownedPids": sorted(owned_pids),
    }


def handle(
    name: str, args: Dict[str, Any], project: Path, home: Path
) -> Dict[str, Any]:
    """Dispatch physical iOS device tool requests."""
    if not isinstance(args, dict):
        raise Fault("INVALID_ARGUMENTS", "Tool arguments must be an object.", 2)
    if name == "physical_devices":
        return _handle_devices()
    if name == "physical_install":
        return _handle_install(args, project)
    if name == "physical_start":
        return _handle_start(args, home)
    if name == "physical_stop":
        return _handle_stop(args, home)
    if name == "physical_status":
        return _handle_status(args, home)
    raise Fault("UNKNOWN_TOOL", "Unknown physical device tool.", 2)
