"""AppLoop scenario runner: doctor, scenario listing, offline-check, and scan execution."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .app_exit import Launch, ProcessGone
from .process_control import signal_group

RUNTIME_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_REL_DIR = Path("examples") / "scan-login"
SAMPLE_PROJECT_NAME = "ScanLogin.xcodeproj"
PROVIDER_SPECS: Tuple[Tuple[str, Tuple[str, ...], str], ...] = (
    ("ios-ui", ("providers", "ios-ui", "build.sh"), "libapploop-ui.dylib"),
    ("ios-camera", ("providers", "ios-camera", "build.sh"), "libapploop-camera.dylib"),
    ("media", ("providers", "media", "build.sh"), "apploop-media"),
)
VALID_VARIANTS = ("fixed", "buggy")
OFFLINE_SCENARIO_NAME = "offline-check"
OFFLINE_SYNTHETIC_CODE = "apploop-offline-synthetic-0001"

DEFAULT_POLL_INTERVAL = 0.05
DEFAULT_UI_TIMEOUT = 10.0
DEFAULT_CAMERA_READY_TIMEOUT = 10.0
DEFAULT_CAMERA_DELIVERY_TIMEOUT = 8.0
DEFAULT_NETWORK_TIMEOUT = 8.0
DEFAULT_NEGATIVE_WAIT = 2.0
DEFAULT_EXPECT_TIMEOUT = 8.0
DEFAULT_BUILD_TIMEOUT = 120.0
DEFAULT_MEDIA_TIMEOUT = 30.0
DEFAULT_HTTP_TIMEOUT = 5.0
DOCTOR_TIMEOUT = 4.0
_SOURCE_SUFFIXES = {
    ".swift", ".m", ".mm", ".h", ".c", ".cc", ".cpp", ".hpp", ".metal",
    ".pbxproj", ".xcconfig", ".xcscheme", ".xcworkspacedata", ".plist", ".entitlements",
    ".storyboard", ".xib", ".strings", ".stringsdict", ".xcstrings", ".resolved",
}
_SOURCE_EXCLUDED_DIRS = {
    "build", "derived", "deriveddata", "vendor", "vendors", "pods", "carthage",
    "node_modules", "xcuserdata", "sourcepackages", "checkouts", "__pycache__",
}
_SOURCE_FILES = {"Podfile", "Podfile.lock", "Cartfile", "Cartfile.resolved",
                 "project.yml", "project.yaml"}

_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9:/])(?:/[A-Za-z0-9._@+\-]+){2,}")


class _RunnerError(Exception):
    def __init__(self, code: str, message: str, exit_code: int = 4, step: int = 0) -> None:
        super().__init__(message)
        self.code, self.message, self.exit_code, self.step = code, message, exit_code, step


def _check_cancelled(cancelled: Optional[Callable[[], bool]]) -> None:
    if cancelled is not None and cancelled():
        raise InterruptedError("Run cancelled")


def _emit_progress(progress: Optional[Callable[[str], None]], stage: str) -> None:
    if progress is not None:
        progress(stage)


def _poll_sleep(deadline: float) -> None:
    time.sleep(min(DEFAULT_POLL_INTERVAL, max(0.005, deadline - time.monotonic())))


def _sanitize(value: Any, hide: Sequence[str] = ()) -> Any:
    if isinstance(value, str):
        out = value
        for secret in hide:
            if secret:
                out = out.replace(secret, "<redacted>")
        return _ABS_PATH_RE.sub("<path>", out)
    if isinstance(value, (list, tuple)):
        return [_sanitize(item, hide) for item in value]
    if isinstance(value, dict):
        return {str(k): _sanitize(v, hide) for k, v in value.items()}
    return value


def _redact(value: Any, reports_mod: Any, hide: Sequence[str] = ()) -> Any:
    cleaned = _sanitize(value, hide)
    if reports_mod is not None and hasattr(reports_mod, "redact"):
        cleaned = reports_mod.redact(cleaned)
    return _sanitize(cleaned, hide)


def _classify_error(exc: Exception, step: int, hide: Sequence[str]) -> Tuple[str, int, Dict[str, Any]]:
    if isinstance(exc, InterruptedError):
        return "cancelled", 5, {"code": "CANCELLED", "message": "Run cancelled", "step": step}
    if isinstance(exc, _RunnerError):
        return "error", exc.exit_code, {"code": exc.code, "message": exc.message, "step": exc.step}
    return "error", 4, {"code": "EXECUTION_ERROR", "message": _sanitize(str(exc), hide), "step": step}


def _atomic_write_bytes(dest: Path, data: bytes, tmp_dir: Optional[Path] = None) -> None:
    target_dir = tmp_dir if tmp_dir is not None else dest.parent
    target_dir.mkdir(parents=True, exist_ok=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".apploop-", dir=str(target_dir))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, dest)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_json(dest: Path, payload: Dict[str, Any], tmp_dir: Optional[Path] = None) -> None:
    _atomic_write_bytes(dest, json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"), tmp_dir)


def _read_json_dict(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return None


def _run_subprocess_bounded(
    cmd: Sequence[str], timeout: float, cancelled: Optional[Callable[[], bool]],
    error_code: str, label: str, step: int = 0,
) -> None:
    _check_cancelled(cancelled)
    try:
        proc = subprocess.Popen(list(cmd), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
    except FileNotFoundError as exc:
        raise _RunnerError("MISSING_CAPABILITY", f"Executable not found for {label}", 3, step) from exc
    except OSError as exc:
        raise _RunnerError(error_code, f"Failed to start {label}: {_sanitize(str(exc))}", 4, step) from exc
    deadline = time.monotonic() + timeout
    try:
        while True:
            rc = proc.poll()
            if rc is not None:
                if rc != 0:
                    raise _RunnerError(error_code, f"{label} failed with exit code {rc}", 4, step)
                return
            _check_cancelled(cancelled)
            if time.monotonic() >= deadline:
                raise _RunnerError(error_code, f"{label} timed out after {int(timeout)}s", 4, step)
            _poll_sleep(deadline)
    finally:
        if proc.poll() is None:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    signal_group(proc, sig)
                    proc.wait(timeout=1.0)
                    break
                except ProcessLookupError:
                    break
                except subprocess.TimeoutExpired:
                    continue


def _doctor_command(*args: str) -> Optional[str]:
    try:
        result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=DOCTOR_TIMEOUT,
                                encoding="utf-8", errors="replace", check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _simulator_sdk() -> Dict[str, Optional[str]]:
    # The full xcodebuild SDK listing can time out under simultaneous builds.
    # Query only the two fields we expose. Keep each probe independently bounded.
    version = _doctor_command("xcrun", "--sdk", "iphonesimulator", "--show-sdk-version")
    build = (_doctor_command("xcrun", "--sdk", "iphonesimulator", "--show-sdk-build-version")
             if version else None)
    version_pattern = r"[0-9]{1,3}(?:[.][0-9]{1,3}){0,3}"
    build_pattern = r"[A-Za-z0-9]{1,32}"
    if not re.fullmatch(version_pattern, version or "") or not re.fullmatch(build_pattern, build or ""):
        sdk = _doctor_command("xcodebuild", "-version", "-sdk", "iphonesimulator")
        fields = dict(line.split(": ", 1) for line in (sdk or "").splitlines() if ": " in line)
        version = fields.get("SDKVersion") or version
        build = fields.get("ProductBuildVersion") or build
    return {
        "SDKVersion": version if re.fullmatch(version_pattern, version or "") else None,
        "ProductBuildVersion": build if re.fullmatch(build_pattern, build or "") else None,
    }


def _xcode_checks() -> List[Dict[str, Any]]:
    developer = _doctor_command("xcode-select", "-p")
    xcode = _doctor_command("xcodebuild", "-version")
    sdk_fields = _simulator_sdk()
    simctl = _doctor_command("xcrun", "--find", "simctl")
    runtimes_json = _doctor_command("xcrun", "simctl", "list", "runtimes", "--json") if simctl else None

    xcode_fields = (xcode or "").splitlines()
    runtime_info = []
    try:
        runtime_data = json.loads(runtimes_json or "{}")
    except ValueError:
        runtime_data = {}
    runtimes = runtime_data.get("runtimes") if isinstance(runtime_data, dict) else None
    if isinstance(runtimes, list):
        for item in runtimes:
            if not isinstance(item, dict) or not isinstance(item.get("identifier"), str):
                continue
            if item.get("platform") == "iOS" or ".SimRuntime.iOS-" in item["identifier"]:
                runtime_info.append({
                    "identifier": item["identifier"], "version": str(item.get("version", "")),
                    "build": str(item.get("buildversion", "")), "available": item.get("isAvailable") is True,
                })
    return _sanitize([
        {"name": "xcode-select", "ok": bool(developer),
         "detail": "Developer tools selected" if developer else "Xcode command-line tools are unavailable"},
        {"name": "xcode", "ok": bool(xcode_fields),
         "detail": " ".join(xcode_fields) if xcode_fields else "Full Xcode installation is unavailable"},
        {"name": "iphoneSimulatorSDK", "ok": bool(sdk_fields.get("SDKVersion")),
         "version": sdk_fields.get("SDKVersion"), "build": sdk_fields.get("ProductBuildVersion")},
        {"name": "simctl", "ok": bool(simctl), "detail": "available" if simctl else "missing"},
        {"name": "iosSimulatorRuntimes", "ok": any(item["available"] for item in runtime_info),
         "runtimes": sorted(runtime_info, key=lambda item: item["identifier"])},
    ])


def doctor(project: Path) -> Dict[str, Any]:
    """Cheap, read-only, JSON-safe environment and runtime capability check."""
    py_ok = sys.version_info >= (3, 9)
    checks: List[Dict[str, Any]] = [
        {"name": "python", "ok": py_ok, "detail": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"},
    ]
    missing: List[str] = [] if py_ok else ["python>=3.9"]
    for tool in ("bash", "xcodebuild", "xcrun"):
        found = shutil.which(tool) is not None
        checks.append({"name": tool, "ok": found, "detail": "available" if found else "missing"})
        if not found:
            missing.append(tool)
    xcode_checks = _xcode_checks()
    checks.extend(xcode_checks)
    missing.extend(item["name"] for item in xcode_checks if not item["ok"])
    missing_providers = ["/".join(p) for _, p, _ in PROVIDER_SPECS if not RUNTIME_ROOT.joinpath(*p).is_file()]
    missing.extend(missing_providers)
    checks.append({"name": "providers", "ok": not missing_providers, "detail": "available" if not missing_providers else "missing", "missing": missing_providers})
    sample_ok = (RUNTIME_ROOT / SAMPLE_REL_DIR / SAMPLE_PROJECT_NAME).exists()
    checks.append({"name": "sample", "ok": sample_ok, "detail": "available" if sample_ok else "missing"})
    if not sample_ok:
        missing.append("examples/scan-login/ScanLogin.xcodeproj")
    proj_ok = Path(project).is_dir()
    checks.append({"name": "project", "ok": proj_ok, "detail": "directory" if proj_ok else "missing"})
    if not proj_ok:
        missing.append("project")
    overall_ok = all(bool(item["ok"]) for item in checks)
    return {"ok": overall_ok, "exitCode": 0 if overall_ok else 3, "checks": checks,
            "missing": missing, "offlineCheckAvailable": py_ok and proj_ok}


def list_scenarios(project: Path) -> List[Dict[str, Any]]:
    """Return available scenarios from apploop.scenarios, apploop.smoke, plus offline-check."""
    from . import scenarios as scenarios_mod, smoke as smoke_mod

    proj = Path(project)
    result: List[Dict[str, Any]] = []
    seen = set()
    for source_items in (scenarios_mod.list_scenarios(proj), smoke_mod.list_scenarios(proj)):
        for item in source_items:
            cleaned = _sanitize(dict(item))
            name = str(cleaned.get("name", ""))
            if not name:
                continue
            if name in seen or name == OFFLINE_SCENARIO_NAME:
                raise ValueError(f"Scenario name collision: {name}")
            seen.add(name)
            result.append(cleaned)
    result.append({
        "name": OFFLINE_SCENARIO_NAME, "source": "builtin", "requiresDevice": False,
        "description": "Offline localhost login/network and redaction verification without simulator",
    })
    return result


def _make_report(
    scenario: str, outcome: str, exit_code: int, cleanup: str, failure: Optional[Dict[str, Any]],
    assertions: List[Dict[str, Any]], inputs: Dict[str, Any], unverified: List[str],
    reports_mod: Any, hide: Sequence[str] = (),
) -> Dict[str, Any]:
    clean_failure = None
    if failure is not None:
        clean_failure = {
            "code": str(failure["code"]),
            "message": str(_redact(str(failure.get("message", "")), reports_mod, hide)),
            "step": int(failure.get("step", 0)),
        }
        if "crash" in failure:
            clean_failure["crash"] = _redact(failure["crash"], reports_mod, hide)
    return {
        "scenario": str(_sanitize(scenario, hide)),
        "outcome": outcome,
        "exitCode": exit_code,
        "cleanup": cleanup,
        "failure": clean_failure,
        "assertions": _redact(assertions, reports_mod, hide),
        "inputs": _redact(inputs, reports_mod, hide),
        "unverified": _redact(unverified, reports_mod, hide),
    }


def _write_timeline(artifacts_dir: Path, events: List[Dict[str, Any]], reports_mod: Any, hide: Sequence[str] = ()) -> None:
    sanitized = _redact(events, reports_mod, hide)
    _atomic_write_json(artifacts_dir / "timeline.json", {"events": sanitized})


def _record_event(events: List[Dict[str, Any]], kind: str, step: int = 0, **extra: Any) -> None:
    events.append({"ts": round(time.time(), 3), "event": kind, "step": step, **extra})


def _execute_offline_check(
    variant: str, work: Path, cancelled: Optional[Callable[[], bool]], progress: Optional[Callable[[str], None]],
) -> Dict[str, Any]:
    from apploop import login as login_mod, reports as reports_mod

    artifacts_dir = work / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    events: List[Dict[str, Any]] = []
    assertions: List[Dict[str, Any]] = []
    secret_code = OFFLINE_SYNTHETIC_CODE
    code_digest = hashlib.sha256(secret_code.encode("utf-8")).hexdigest()[:16]
    hide = (secret_code, "synthetic-secret-token")
    unverified = ["simulator", "device_install", "camera_plugin", "ui_bridge", "app_build"]
    inputs = {"mode": OFFLINE_SCENARIO_NAME, "variant": variant, "codeDigest": code_digest}
    try:
        _check_cancelled(cancelled)
        _emit_progress(progress, "offline_login")
        _record_event(events, "offline_check_start", step=1)
        with login_mod.LoginServer(200, secret_code) as server:
            _check_cancelled(cancelled)
            if urllib.parse.urlparse(server.url).hostname not in ("127.0.0.1", "localhost"):
                raise _RunnerError("INVALID_LOGIN_URL", "Login server must bind to localhost", 4, 1)
            req = urllib.request.Request(
                server.url, data=json.dumps({"code": secret_code}).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=DEFAULT_HTTP_TIMEOUT) as resp:
                    http_status = int(resp.status)
                    resp.read()
            except urllib.error.HTTPError as err:
                http_status = int(err.code)
            events_clean = secret_code not in json.dumps(server.events)
            assertions.extend([
                {"name": "offline_login_http_status", "passed": http_status == 200, "message": f"Expected HTTP 200, got {http_status}"},
                {"name": "offline_login_count", "passed": server.count == 1, "message": f"Expected 1 login request, got {server.count}"},
                {"name": "offline_login_matched", "passed": bool(server.matched), "message": f"Matched digest {code_digest}: {bool(server.matched)}"},
                {"name": "offline_login_events_redacted", "passed": events_clean, "message": "Login events redacted" if events_clean else "Raw code leaked"},
            ])
            _record_event(events, "offline_login_done", step=1, status=http_status, count=server.count, matched=bool(server.matched))

        _check_cancelled(cancelled)
        _emit_progress(progress, "offline_redaction")
        probe = {"token": "synthetic-secret-token", "code": secret_code, "path": "/Users/example/private/secret.txt"}
        redacted = reports_mod.redact(probe)
        dump = json.dumps(redacted) if isinstance(redacted, dict) else ""
        redact_ok = (isinstance(redacted, dict) and set(probe).issubset(redacted)
                     and all(value not in dump for value in (*hide, "/Users/example")))
        assertions.append({"name": "offline_reports_redact", "passed": redact_ok, "message": "Redaction check passed" if redact_ok else "Redaction check failed"})
        _record_event(events, "offline_redaction_done", step=2, ok=redact_ok)
        _write_timeline(artifacts_dir, events, reports_mod, hide)
        _emit_progress(progress, "done")
        failed = [a for a in assertions if not a["passed"]]
        if failed:
            return _make_report(OFFLINE_SCENARIO_NAME, "failed", 1, "complete", {"code": "ASSERTION_FAILED", "message": failed[0]["message"], "step": 2 if failed[0]["name"] == "offline_reports_redact" else 1}, assertions, inputs, unverified, reports_mod, hide)
        return _make_report(OFFLINE_SCENARIO_NAME, "passed", 0, "complete", None, assertions, inputs, unverified, reports_mod, hide)
    except Exception as exc:
        outcome, exit_code, failure = _classify_error(exc, 1, hide)
        _record_event(events, outcome, step=failure["step"], failureCode=failure["code"])
        _write_timeline(artifacts_dir, events, reports_mod, hide)
        return _make_report(OFFLINE_SCENARIO_NAME, outcome, exit_code, "complete", failure, assertions, inputs, unverified, reports_mod, hide)


def _resolve_app_target(project: Path, app_cfg: Dict[str, Any]) -> Tuple[Path, str, str, bool]:
    raw_path, scheme = app_cfg.get("path"), app_cfg.get("scheme")
    if not isinstance(raw_path, str) or not raw_path or not isinstance(scheme, str) or not scheme:
        raise _RunnerError("INVALID_SCENARIO", "Scenario app.path and app.scheme are required", 2, 0)
    sample_root = (RUNTIME_ROOT / SAMPLE_REL_DIR).resolve()
    if raw_path == "@sample":
        if not (sample_root / SAMPLE_PROJECT_NAME).exists():
            raise _RunnerError("MISSING_CAPABILITY", "Bundled sample project is missing", 3, 0)
        return sample_root, SAMPLE_PROJECT_NAME, scheme, True
    rel = Path(raw_path)
    if rel.is_absolute() or ".." in rel.parts:
        raise _RunnerError("INVALID_SCENARIO", "Scenario app.path must be project-relative without '..'", 2, 0)
    proj_root = Path(project).resolve()
    if not proj_root.is_dir():
        raise _RunnerError("PROJECT_NOT_FOUND", "Project directory does not exist", 2, 0)
    target = (proj_root / rel).resolve()
    if target != proj_root and proj_root not in target.parents:
        raise _RunnerError("INVALID_SCENARIO", "Scenario app.path escapes project root", 2, 0)
    if not target.exists():
        raise _RunnerError("PROJECT_NOT_FOUND", "Specified app project path does not exist", 2, 0)
    return proj_root, raw_path, scheme, (target == sample_root or sample_root in target.parents or proj_root == sample_root)


def _build_providers(providers_dir: Path, cancelled: Optional[Callable[[], bool]]) -> Dict[str, Path]:
    if shutil.which("bash") is None:
        raise _RunnerError("MISSING_CAPABILITY", "bash is required to build providers", 3, 0)
    scripts = []
    for name, rel_parts, out_name in PROVIDER_SPECS:
        script_path = RUNTIME_ROOT.joinpath(*rel_parts)
        if not script_path.is_file():
            raise _RunnerError("MISSING_PROVIDER", f"Missing provider script {'/'.join(rel_parts)}", 3, 0)
        scripts.append((name, script_path, providers_dir / out_name))
    providers_dir.mkdir(parents=True, exist_ok=True)
    outputs: Dict[str, Path] = {}
    for name, script_path, out_path in scripts:
        _run_subprocess_bounded(["bash", str(script_path), str(out_path)], DEFAULT_BUILD_TIMEOUT, cancelled, "PROVIDER_BUILD_FAILED", f"provider {name}")
        if not out_path.is_file() or out_path.stat().st_size == 0:
            raise _RunnerError("MISSING_PLUGIN", f"Provider {name} did not produce output artifact", 3, 0)
        outputs[name] = out_path
    return outputs


def _ui_request(docs_dir: Path, action: str, target: Optional[str], cancelled: Optional[Callable[[], bool]], timeout: float, step: int) -> Dict[str, Any]:
    req_id = uuid.uuid4().hex
    payload: Dict[str, Any] = {"id": req_id, "action": action}
    if target is not None:
        payload["target"] = target
    _atomic_write_json(docs_dir / "apploop-ui.in", payload)
    out_path, deadline = docs_dir / "apploop-ui.out", time.monotonic() + timeout
    while True:
        _check_cancelled(cancelled)
        resp = _read_json_dict(out_path)
        if resp is not None and resp.get("id") == req_id:
            if not resp.get("ok"):
                raise _RunnerError("UI_ERROR", _sanitize(str(resp.get("error") or f"UI {action} failed")), 4, step)
            return resp
        if time.monotonic() >= deadline:
            raise _RunnerError("UI_TIMEOUT", f"Timed out waiting for UI {action} response", 4, step)
        _poll_sleep(deadline)


def _wait_camera(
    docs_dir: Path, predicate: Callable[[Dict[str, Any]], bool], timeout: float,
    cancelled: Optional[Callable[[], bool]], timeout_code: str, timeout_msg: str, step: int,
) -> Dict[str, Any]:
    status_path, deadline = docs_dir / "apploop-camera.json", time.monotonic() + timeout
    while True:
        _check_cancelled(cancelled)
        status = _read_json_dict(status_path)
        if status is not None:
            if status.get("error"):
                raise _RunnerError("CAMERA_ERROR", _sanitize(str(status["error"])), 4, step)
            if predicate(status):
                return status
        if time.monotonic() >= deadline:
            raise _RunnerError(timeout_code, timeout_msg, 4, step)
        _poll_sleep(deadline)


def _wait_visible(
    docs_dir: Path, element_id: str, want_visible: bool, timeout: float,
    cancelled: Optional[Callable[[], bool]], step: int,
) -> Tuple[bool, List[str]]:
    deadline, last_visible = time.monotonic() + timeout, []
    while True:
        _check_cancelled(cancelled)
        # The assertion deadline controls new polls. A snapshot already
        # in flight has its own bounded bridge response timeout.
        resp = _ui_request(docs_dir, "snapshot", None, cancelled, DEFAULT_UI_TIMEOUT, step)
        last_visible = [str(v) for v in resp.get("visible", [])]
        if (element_id in last_visible) == want_visible:
            return True, last_visible
        if time.monotonic() >= deadline:
            return False, last_visible
        _poll_sleep(deadline)
        _check_cancelled(cancelled)
        if time.monotonic() >= deadline:
            return False, last_visible


def _project_source_identity(rel_app_path: str, scheme: str, is_sample: bool) -> str:
    if is_sample:
        return "sample:scan-login"
    digest = hashlib.sha256(f"{rel_app_path}:{scheme}".encode("utf-8")).hexdigest()[:16]
    return f"project:{digest}"


def _tree_digest(
    root: Path, cancelled: Optional[Callable[[], bool]], *, sources_only: bool = False,
    exclude: Optional[Path] = None,
) -> str:
    """Hash sorted relative filenames and file contents without following symlinks."""
    tree = hashlib.sha256()
    for directory, subdirs, names in os.walk(root, followlinks=False):
        _check_cancelled(cancelled)
        current = Path(directory)
        subdirs[:] = sorted(
            name for name in subdirs
            if not (current / name).is_symlink() and current / name != exclude
            and (not sources_only or (not name.startswith(".") and name.lower() not in _SOURCE_EXCLUDED_DIRS))
        )
        for name in sorted(names):
            item = current / name
            relative = item.relative_to(root)
            asset_metadata = name == "Contents.json" and any(
                part.endswith(".xcassets") for part in relative.parts[:-1]
            )
            if sources_only:
                if "project.xcworkspace" in relative.parts and name != "Package.resolved":
                    continue
                if item.suffix.lower() not in _SOURCE_SUFFIXES and name not in _SOURCE_FILES and not asset_metadata:
                    continue
            if not stat.S_ISREG(item.lstat().st_mode):
                continue
            digest = hashlib.sha256()
            fd = os.open(item, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as source:
                if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                    continue
                while True:
                    _check_cancelled(cancelled)
                    data = source.read(1024 * 1024)
                    if not data:
                        break
                    digest.update(data)
            encoded = os.fsencode(relative.as_posix())
            tree.update(len(encoded).to_bytes(8, "big"))
            tree.update(encoded)
            tree.update(digest.digest())
    return tree.hexdigest()


def _format_build_diagnostics(diagnostics: Any, reports_mod: Any, hide: Sequence[str]) -> str:
    if not isinstance(diagnostics, list) or not diagnostics:
        return "App build failed (0 diagnostics)"
    token_re = re.compile(r"(?i)(bearer\s+\S+|(?:token|secret|password|apikey|api_key)\s*[:=]\s*\S+)")
    parts: List[str] = []
    for item in diagnostics[:5]:
        if not isinstance(item, dict):
            continue
        fname = Path(str(item.get("file") or "unknown")).name
        line = int(item.get("line") or 0)
        msg = token_re.sub("<redacted>", str(_redact(str(item.get("message") or "build error"), reports_mod, hide)))
        parts.append(f"{fname}:{line}: {msg}" if line > 0 else f"{fname}: {msg}")
    summary = "; ".join(parts) if parts else "build error"
    return f"App build failed ({len(diagnostics)} diagnostics): {summary}"


def _run_steps(
    steps: List[Any], docs_dir: Path, server: Any, code_digest: str,
    cancelled: Optional[Callable[[], bool]], assertions: List[Dict[str, Any]],
    events: List[Dict[str, Any]], inputs: Dict[str, Any], launch: Optional[Launch] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], int]:
    delivery_time: Optional[float] = None
    first_fail: Optional[Dict[str, Any]] = None
    last_snapshot: Optional[Dict[str, Any]] = None
    current_step = 0
    expected_requests: Optional[int] = None
    expected_requests_step = 0
    if launch:
        cancelled = launch.guard(cancelled, lambda: current_step)

    def note_fail(msg: str, step: int) -> None:
        nonlocal first_fail
        if first_fail is None:
            first_fail = {"code": "ASSERTION_FAILED", "message": msg, "step": step}

    for idx, step_obj in enumerate(steps, start=1):
        current_step = idx
        _check_cancelled(cancelled)
        if not isinstance(step_obj, dict):
            raise _RunnerError("INVALID_SCENARIO", "Scenario step must be an object", 2, idx)
        if "tap" in step_obj:
            target = str(step_obj["tap"])
            ok, vis = _wait_visible(docs_dir, target, True, DEFAULT_EXPECT_TIMEOUT, cancelled, idx)
            last_snapshot = {"step": idx, "visible": vis}
            assertions.append({"name": f"pre_tap_visible:{target}", "passed": ok, "message": f"Element {target} visible before tap" if ok else f"Element {target} not visible before tap"})
            if not ok:
                note_fail(f"Element {target} not visible before tap", idx)
                break
            resp = _ui_request(docs_dir, "tap", target, cancelled, DEFAULT_UI_TIMEOUT, idx)
            last_snapshot = {"step": idx, "visible": [str(v) for v in resp.get("visible", vis)]}
            _record_event(events, "tap", step=idx, target=target)
        elif "play" in step_obj:
            if step_obj["play"] != "camera":
                raise _RunnerError("INVALID_SCENARIO", "Only play='camera' is supported", 2, idx)
            ready = _wait_camera(docs_dir, lambda s: bool(s.get("ready")), DEFAULT_CAMERA_READY_TIMEOUT, cancelled, "CAMERA_NOT_READY", "Camera plugin did not become ready", idx)
            before = int(ready.get("delivered", 0))
            _record_event(events, "camera_ready", step=idx, delivered=before)
            _atomic_write_bytes(docs_dir / "apploop-camera.play", b"1\n")
            delivered = _wait_camera(docs_dir, lambda s: int(s.get("delivered", 0)) > before and int(s.get("delivered", 0)) > 0, DEFAULT_CAMERA_DELIVERY_TIMEOUT, cancelled, "CAMERA_NOT_DELIVERED", "Camera plugin did not deliver frame after play", idx)
            delivery_time = time.monotonic()
            count = int(delivered.get("delivered", 0))
            inputs["deliveredCount"] = count
            layer = delivered.get("deliveryLayer") or "avcapture-video-data-output"
            inputs["deliveryLayer"] = layer
            assertions.append({"name": "camera_delivered", "passed": count > 0, "message": f"Camera delivered {count} frame(s)"})
            _record_event(events, "camera_delivered", step=idx, delivered=count, deliveryLayer=layer)
        elif "expect" in step_obj:
            expect = step_obj["expect"]
            if not isinstance(expect, dict):
                raise _RunnerError("INVALID_SCENARIO", "expect step must be an object", 2, idx)
            if "requests" in expect:
                want = int(expect["requests"])
                expected_requests, expected_requests_step = want, idx
                if want > 0:
                    deadline = time.monotonic() + DEFAULT_NETWORK_TIMEOUT
                    while server.count < want and time.monotonic() < deadline:
                        _check_cancelled(cancelled)
                        _poll_sleep(deadline)
                    c_ok, m_ok = server.count == want, bool(server.matched)
                    assertions.extend([
                        {"name": "network_request_count", "passed": c_ok, "message": f"Expected {want} POST request(s), observed {server.count}"},
                        {"name": "network_code_matched", "passed": m_ok, "message": f"Code digest {code_digest} matched={m_ok}"},
                    ])
                    if not c_ok:
                        note_fail(f"Expected {want} request(s), got {server.count}", idx)
                    if not m_ok:
                        note_fail(f"Login payload did not match digest {code_digest}", idx)
                else:
                    neg_deadline = (delivery_time if delivery_time is not None else time.monotonic()) + DEFAULT_NEGATIVE_WAIT
                    while time.monotonic() < neg_deadline:
                        _check_cancelled(cancelled)
                        if server.count > 0:
                            break
                        _poll_sleep(neg_deadline)
                    c_ok = server.count == 0
                    assertions.append({"name": "network_request_count", "passed": c_ok, "message": f"Expected 0 POST requests, observed {server.count}"})
                    if not c_ok:
                        note_fail(f"Expected 0 requests, got {server.count}", idx)
                _record_event(events, "expect_requests", step=idx, expected=want, actual=server.count, matched=bool(server.matched))
            for key, want_vis in (("visible", True), ("absent", False)):
                if key in expect:
                    elem = str(expect[key])
                    ok, vis = _wait_visible(docs_dir, elem, want_vis, DEFAULT_EXPECT_TIMEOUT, cancelled, idx)
                    last_snapshot = {"step": idx, "visible": vis}
                    assertions.append({"name": f"ui_{key}:{elem}", "passed": ok, "message": f"Element {elem} is {key}" if ok else f"Expected {elem} to be {key}"})
                    if not ok:
                        note_fail(f"Expected {elem} to be {key}", idx)
                    _record_event(events, f"expect_{key}", step=idx, target=elem, passed=ok)
    _check_cancelled(cancelled)
    if expected_requests is not None:
        no_dup = server.count == expected_requests
        assertions.append({
            "name": "network_no_delayed_duplicate_post",
            "passed": no_dup,
            "message": f"Confirmed {server.count} POST request(s) after assertions" if no_dup else f"Expected {expected_requests} POST request(s) after assertions, observed {server.count}",
        })
        if not no_dup:
            note_fail(f"Delayed duplicate POST detected: expected {expected_requests}, got {server.count}", expected_requests_step or current_step)
        _record_event(events, "recheck_requests", step=current_step, expected=expected_requests, actual=server.count)
    return first_fail, last_snapshot, current_step


def execute(
    project: Path, scenario: str, variant: str, work: Path,
    cancelled: Callable[[], bool], progress: Callable[[str], None],
) -> Dict[str, Any]:
    """Execute a scenario run and return a sanitized report dict."""
    work_path = Path(work)
    artifacts_dir, tmp_dir, derived_dir, providers_dir = work_path / "artifacts", work_path / "tmp", work_path / "derived", work_path / "providers"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    norm_variant = variant or "fixed"
    if norm_variant not in VALID_VARIANTS:
        return _make_report(scenario, "error", 2, "complete", {"code": "INVALID_VARIANT", "message": f"Unsupported variant: {norm_variant}", "step": 0}, [], {"variant": norm_variant}, [], None)
    if scenario == OFFLINE_SCENARIO_NAME:
        return _execute_offline_check(norm_variant, work_path, cancelled, progress)

    from . import build as build_mod, device as device_mod, login as login_mod, reports as reports_mod, scenarios as scenarios_mod, smoke as smoke_mod

    proj_path = Path(project)
    if smoke_mod.match(proj_path, scenario):
        scan_names = {str(item.get("name", "")) for item in scenarios_mod.list_scenarios(proj_path)}
        if scenario in scan_names:
            return _make_report(scenario, "error", 2, "complete", {"code": "SCENARIO_NAME_COLLISION", "message": f"Scenario name collision: {scenario}", "step": 0}, [], {"variant": norm_variant}, [], reports_mod)
        return smoke_mod.execute(proj_path, scenario, norm_variant, work_path, cancelled, progress)

    events, assertions, hide = [], [], []
    inputs: Dict[str, Any] = {"variant": norm_variant, "deliveredCount": 0}
    unverified = ["physical_camera_sensor", "os_camera_permission_prompt", "physical_device_hardware"]
    last_snapshot: Optional[Dict[str, Any]] = None
    outcome, exit_code, failure, cleanup_status, current_step, is_sample = "error", 4, None, "complete", 0, False

    try:
        _check_cancelled(cancelled)
        _emit_progress(progress, "load_scenario")
        try:
            scene = scenarios_mod.load(proj_path, scenario)
        except Exception as exc:
            raise _RunnerError("SCENARIO_LOAD_ERROR", _sanitize(str(exc)), 2, 0) from exc
        if not isinstance(scene, dict) or not isinstance(scene.get("steps"), list):
            raise _RunnerError("INVALID_SCENARIO", "Scenario definition is invalid", 2, 0)
        camera_mode, net_cfg = scene.get("camera"), scene.get("network")
        if camera_mode not in ("qr", "blank") or not isinstance(net_cfg, dict) or not isinstance(net_cfg.get("status"), int):
            raise _RunnerError("INVALID_SCENARIO", "Scenario camera or network config is invalid", 2, 0)
        network_status = int(net_cfg["status"])
        build_project, rel_app_path, scheme, is_sample = _resolve_app_target(proj_path, scene.get("app") or {})
        sample_project = (RUNTIME_ROOT / SAMPLE_REL_DIR / SAMPLE_PROJECT_NAME).resolve()
        capture_sample = (is_sample and scheme == "ScanLogin"
                          and (build_project / rel_app_path).resolve() == sample_project
                          and scenario in {"scan-login", "scan-success", "scan-blank"})
        config_hash = hashlib.sha256(json.dumps(scene, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        identity = _project_source_identity(rel_app_path, scheme, is_sample)
        inputs.update({
            "source": identity, "sourceIdentity": identity,
            "sourceDigest": _tree_digest(build_project, cancelled, sources_only=True, exclude=work_path.resolve()),
            "camera": camera_mode, "networkStatus": network_status, "scheme": scheme, "sample": is_sample,
            "configHash": config_hash,
        })
        _record_event(events, "scenario_loaded", step=0, camera=camera_mode, status=network_status, sample=is_sample)

        _emit_progress(progress, "build_providers")
        providers = _build_providers(providers_dir, cancelled)
        ui_dylib, camera_dylib, media_exe = providers["ios-ui"], providers["ios-camera"], providers["media"]
        _record_event(events, "providers_built", step=0)

        _emit_progress(progress, "generate_media")
        if camera_mode == "qr":
            expected_code = f"apploop-{secrets.token_hex(12)}"
            hide.append(expected_code)
            code_digest, media_arg = hashlib.sha256(expected_code.encode("utf-8")).hexdigest()[:16], expected_code
        else:
            expected_code, code_digest, media_arg = "", "blank", "-"
        inputs["codeDigest"] = code_digest
        frame_path = tmp_dir / "camera-frame.bgra"
        _run_subprocess_bounded([str(media_exe), "generate", "--code", media_arg, "--output", str(frame_path)], DEFAULT_MEDIA_TIMEOUT, cancelled, "MEDIA_GENERATE_FAILED", "media generate")
        if not frame_path.is_file() or frame_path.stat().st_size == 0:
            raise _RunnerError("MEDIA_GENERATE_FAILED", "Media tool produced empty or missing frame", 4, 0)
        _record_event(events, "media_generated", step=0, camera=camera_mode, codeDigest=code_digest)

        _emit_progress(progress, "build_app")
        build_res = build_mod.build(build_project, rel_app_path, scheme, derived_dir, norm_variant, cancelled)
        if not isinstance(build_res, dict) or not build_res.get("ok") or not build_res.get("app") or not build_res.get("bundleId"):
            diags = build_res.get("diagnostics", []) if isinstance(build_res, dict) else []
            b_exit = build_res.get("exitCode", 4) if isinstance(build_res, dict) else 4
            err_exit = b_exit if b_exit in (2, 3, 4) else 4
            err_code = "MISSING_CAPABILITY" if err_exit == 3 else "APP_BUILD_FAILED"
            raise _RunnerError(err_code, _format_build_diagnostics(diags, reports_mod, hide), err_exit, 0)
        app_path, bundle_id = Path(str(build_res["app"])).resolve(), str(build_res["bundleId"])
        if not app_path.is_relative_to(derived_dir.resolve()) or not app_path.is_dir() or app_path.suffix != ".app":
            raise _RunnerError("INVALID_BUILD_PRODUCT", "Expected an app bundle inside DerivedData")
        inputs["appDigest"] = _tree_digest(app_path, cancelled)
        _record_event(events, "app_built", step=0, bundleId=bundle_id, appDigest=inputs["appDigest"])
        for label, path in (("ios-ui", ui_dylib), ("ios-camera", camera_dylib)):
            if not path.is_file():
                raise _RunnerError("MISSING_PLUGIN", f"Required plugin {label} is missing", 3, 0)

        _emit_progress(progress, "start_device")
        device_obj = device_mod.Device(work_path, cancelled)
        terminate_failed, app_launched = False, False
        exited_at = None
        try:
            with login_mod.LoginServer(network_status, expected_code) as server:
                with device_obj as dev:
                    try:
                        _record_event(events, "device_ready", step=0)
                        _emit_progress(progress, "install_app")
                        docs_dir = Path(dev.install(app_path, bundle_id))
                        for stale in ("apploop-ui.in", "apploop-ui.out", "apploop-camera.play", "apploop-camera.json"):
                            try:
                                (docs_dir / stale).unlink()
                            except FileNotFoundError:
                                pass
                        _atomic_write_bytes(docs_dir / "apploop-camera.bgra", frame_path.read_bytes())
                        _emit_progress(progress, "launch_app")
                        env = {"APPLOOP_LOGIN_URL": server.url, "APPLOOP_CAMERA": "1", "APPLOOP_TARGET_BUNDLE": bundle_id, "APPLOOP_UI": "1"}
                        started = time.time()
                        pid = dev.launch(bundle_id, env, [ui_dylib, camera_dylib])
                        launch = Launch(app_path, bundle_id, dev.udid, started, pid)
                        app_launched = True
                        _record_event(events, "app_launched", step=0, bundleId=bundle_id)

                        _emit_progress(progress, "run_steps")
                        try:
                            first_fail, last_snapshot, current_step = _run_steps(
                                scene["steps"], docs_dir, server, code_digest, cancelled, assertions, events, inputs, launch)
                        except ProcessGone as exc:
                            current_step = exc.step
                            exited_at = exc.ended
                            _record_event(events, "app_exited", step=current_step)
                        else:
                            outcome, exit_code, failure = ("failed", 1, first_fail) if first_fail is not None else ("passed", 0, None)
                            if failure:
                                _record_event(events, outcome, step=failure["step"], failureCode=failure["code"])
                    except Exception as exc:
                        outcome, exit_code, failure = _classify_error(exc, current_step, hide)
                        _record_event(events, outcome, step=failure["step"], failureCode=failure["code"])
                    finally:
                        _emit_progress(progress, "collect_artifacts")
                        if app_launched and capture_sample and outcome != "cancelled" and exited_at is None:
                            try:
                                screenshot = tmp_dir / "screenshot.png"
                                dev.screenshot(screenshot)
                                if screenshot.is_symlink() or not screenshot.is_file():
                                    raise OSError("Invalid screenshot")
                                screenshot.replace(artifacts_dir / "screenshot.png")
                                _record_event(events, "screenshot_captured", step=current_step)
                            except Exception:
                                _record_event(events, "screenshot_failed", step=current_step)
                        _emit_progress(progress, "cleanup")
                        if app_launched and exited_at is None:
                            try:
                                dev.terminate(bundle_id)
                            except InterruptedError:
                                if outcome != "cancelled":
                                    terminate_failed = True
                            except Exception:
                                terminate_failed = True
        finally:
            dev_cleanup = getattr(device_obj, "cleanup", "failed")
            cleanup_status = "complete" if (dev_cleanup == "complete" and not terminate_failed) else "failed"
            _record_event(events, "cleanup", step=current_step, status=cleanup_status)
        if exited_at is not None:
            # Return the simulator lease while macOS finishes writing the incident.
            _check_cancelled(cancelled)
            _emit_progress(progress, "diagnose_exit")
            failure = dict(launch.diagnose(cancelled, ended=exited_at), step=current_step)
            _record_event(events, "error", step=current_step, failureCode=failure["code"])
        if cleanup_status != "complete" and exit_code == 0:
            outcome, exit_code, failure = "error", 4, {"code": "CLEANUP_FAILED", "message": "Device cleanup failed", "step": current_step}
    except Exception as exc:
        outcome, exit_code, failure = _classify_error(exc, current_step, hide)
        _record_event(events, outcome, step=failure["step"], failureCode=failure["code"])
    finally:
        if last_snapshot is not None:
            _atomic_write_json(artifacts_dir / "ui-snapshot.json", _redact(last_snapshot, reports_mod, hide), tmp_dir)
        _write_timeline(artifacts_dir, events, reports_mod, hide)
        for owned in (derived_dir, providers_dir, tmp_dir):
            shutil.rmtree(owned, ignore_errors=True)
        _emit_progress(progress, "done")
    return _make_report(scenario, outcome, exit_code, cleanup_status, failure, assertions, inputs, unverified, reports_mod, hide)
