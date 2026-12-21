"""Disposable iOS Simulator lifecycle and serialization provider for AppLoop."""

from __future__ import annotations

from contextlib import ExitStack
import fcntl
import json
import os
import plistlib
import re
import stat
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from .core import _atomic_json

SIMCTL_LIST_TIMEOUT = 30.0
SIMCTL_CREATE_TIMEOUT = 60.0
SIMCTL_BOOT_TIMEOUT = 180.0
SIMCTL_INSTALL_TIMEOUT = 120.0
SIMCTL_LAUNCH_TIMEOUT = 60.0
SIMCTL_IO_TIMEOUT = 30.0
SIMCTL_CLEANUP_TIMEOUT = 60.0
SIMCTL_RECOVERY_TIMEOUT = 10.0
LOCK_TIMEOUT = 300.0
POLL_INTERVAL = 0.1

_UUID_RE = re.compile(r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$")
_DEVICE_NAME_RE = re.compile(r"apploop-[0-9a-f]{32}")
_DEVICE_JOURNAL = ".device.json"
_DEVICE_INTENT = ".device-intent.json"
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_LOCK_FLAGS = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
_WAIT_TICKET_RE = re.compile(r"wait-([0-9]{20})-[0-9a-f]{32}")
_BUNDLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_LAUNCH_PID_RE = re.compile(r":\s*(\d+)\s*$")


class DeviceError(RuntimeError):
    """Raised when a simulator operation fails."""


def _default_lock_path() -> Path:
    base = os.environ.get("APPLOOP_HOME")
    if base:
        root = Path(base)
    else:
        root = Path.home() / "Library" / "Application Support" / "AppLoop"
    return root / "device.lock"


def _try_file_lock(fd: int) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def _open_lock_file(path, *, dir_fd=None) -> int:
    fd = os.open(path, _LOCK_FLAGS | os.O_CREAT, 0o600, dir_fd=dir_fd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise DeviceError("device lock must be a regular file")
    return fd


def _is_ticket(info: os.stat_result) -> bool:
    return (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
            and info.st_nlink == 1 and info.st_size == 0)


def _remove_ticket(directory: int, name: str, identity: os.stat_result) -> None:
    try:
        current = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if _is_ticket(current) and os.path.samestat(identity, current):
            os.unlink(name, dir_fd=directory)
    except FileNotFoundError:
        pass


def _ticket_is_live(directory: int, name: str) -> bool:
    try:
        identity = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if not _is_ticket(identity):
            return False
        fd = os.open(name, _LOCK_FLAGS, dir_fd=directory)
    except FileNotFoundError:
        return False
    try:
        if not os.path.samestat(identity, os.fstat(fd)):
            return False
        if not _try_file_lock(fd):
            return True
        # The ticket's owner exited. Its kernel lock disappeared even if the
        # owner was killed before it could remove the directory entry.
        _remove_ticket(directory, name, identity)
        return False
    finally:
        os.close(fd)


def _check_cancelled(cancelled: Optional[Callable[[], bool]]) -> None:
    if cancelled is not None and cancelled():
        raise InterruptedError("operation cancelled")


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


def _run_simctl(
    args: list[str],
    *,
    timeout: float,
    cancelled: Optional[Callable[[], bool]] = None,
    env: Optional[dict[str, str]] = None,
) -> tuple[int, str, str]:
    _check_cancelled(cancelled)
    cmd = ["xcrun", "simctl", *args]
    with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
        proc = subprocess.Popen(
            cmd,
            stdout=out_f,
            stderr=err_f,
            env=env,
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
                    raise DeviceError(f"simctl {' '.join(args[:2])} timed out after {timeout}s")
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


def _parse_version(version: str) -> tuple[int, ...]:
    parts = []
    for token in re.split(r"[.-]", version):
        if token.isdigit():
            parts.append(int(token))
    return tuple(parts)


def _select_runtime_and_device_type(simctl_json: dict[str, Any], model: str = "iphone") -> tuple[str, str]:
    family = {"iphone": "iPhone", "ipad": "iPad"}.get(model)
    if family is None:
        raise ValueError("Unsupported simulator model.")
    runtimes = simctl_json.get("runtimes", [])
    ios_runtimes = []
    for rt in runtimes:
        if not isinstance(rt, dict):
            continue
        if not rt.get("isAvailable", False):
            continue
        ident = str(rt.get("identifier", ""))
        platform = str(rt.get("platform", ""))
        if platform == "iOS" or "SimRuntime.iOS-" in ident:
            ver = _parse_version(str(rt.get("version", "")) or ident)
            ios_runtimes.append((ver, ident, rt))

    if not ios_runtimes:
        raise DeviceError("no available iOS Simulator runtime found")

    ios_runtimes.sort(key=lambda item: item[0], reverse=True)
    _, runtime_id, runtime_obj = ios_runtimes[0]

    supported = runtime_obj.get("supportedDeviceTypes")
    candidates: list[dict[str, Any]] = []
    if isinstance(supported, list) and supported:
        candidates = [d for d in supported if isinstance(d, dict)]
    else:
        devicetypes = simctl_json.get("devicetypes", [])
        if isinstance(devicetypes, list):
            candidates = [d for d in devicetypes if isinstance(d, dict)]

    devices = [
        d for d in candidates
        if family in str(d.get("identifier", "")) or family in str(d.get("name", ""))
    ]
    if not devices:
        raise DeviceError(f"no {family} device type available for runtime {runtime_id}")

    def _device_rank(d: dict[str, Any]) -> tuple[int, tuple[int, ...], str]:
        ident = str(d.get("identifier", ""))
        is_se = 0 if "SE" in ident else 1
        nums = tuple(int(n) for n in re.findall(r"\d+", ident))
        return (is_se, nums, ident)

    devices.sort(key=_device_rank, reverse=True)
    device_type_id = str(devices[0].get("identifier", ""))
    if not device_type_id:
        raise DeviceError(f"selected {family} device type has empty identifier")
    return runtime_id, device_type_id


def _validate_bundle(bundle: str) -> str:
    if not isinstance(bundle, str) or not _BUNDLE_RE.match(bundle):
        raise ValueError(f"invalid bundle identifier: {bundle!r}")
    return bundle


def _destroy_device(udid: str, timeout: float) -> bool:
    try:
        _run_simctl(["shutdown", udid], timeout=timeout)
    except (DeviceError, OSError):
        pass
    try:
        rc, _, _ = _run_simctl(["delete", udid], timeout=timeout)
        return rc == 0
    except (DeviceError, OSError):
        return False


def _remove_scratch_tree(parent: int, name: str, filesystem: int) -> None:
    directory = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent)
    try:
        if os.fstat(directory).st_dev != filesystem:
            raise DeviceError("scratch directory crosses a filesystem boundary")
        for child in os.listdir(directory):
            if stat.S_ISDIR(os.stat(child, dir_fd=directory, follow_symlinks=False).st_mode):
                _remove_scratch_tree(directory, child, filesystem)
            else:
                os.unlink(child, dir_fd=directory)
    finally:
        os.close(directory)
    os.rmdir(name, dir_fd=parent)


def _remove_recovered_scratch(directory: int) -> bool:
    filesystem = os.fstat(directory).st_dev
    complete = True
    for name in ("derived", "providers", "tmp", "AppLoopUI.dylib"):
        try:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError:
            complete = False
            continue
        try:
            if name == "AppLoopUI.dylib" and stat.S_ISREG(info.st_mode):
                os.unlink(name, dir_fd=directory)
            elif name != "AppLoopUI.dylib" and stat.S_ISDIR(info.st_mode):
                _remove_scratch_tree(directory, name, filesystem)
            else:
                complete = False
        except (DeviceError, OSError):
            complete = False
    return complete


def _read_journal(directory: int, name: str) -> tuple[dict, float]:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > 512):
            raise ValueError("Invalid device journal.")
        fields = json.loads(os.read(fd, 513), object_pairs_hook=tuple)
        if not isinstance(fields, tuple) or any(not isinstance(pair, tuple) or len(pair) != 2 for pair in fields):
            raise ValueError("Invalid device journal.")
        result = dict(fields)
        if len(result) != len(fields):
            raise ValueError("Invalid device journal.")
        return result, info.st_mtime
    finally:
        os.close(fd)


def recover_device(work: Path, *, allow_intent: bool = False) -> bool:
    """Clean up a verified simulator and scratch data under the worker lease."""
    try:
        with ExitStack() as stack:
            root = os.open(work.parent.parent, _DIRECTORY_FLAGS)
            stack.callback(os.close, root)
            run = os.open(work.parent.name, _DIRECTORY_FLAGS, dir_fd=root)
            stack.callback(os.close, run)
            directory = os.open(work.name, _DIRECTORY_FLAGS, dir_fd=run)
            stack.callback(os.close, directory)
            info = os.fstat(directory)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                return False

            intent_only = False
            try:
                journal, _ = _read_journal(directory, _DEVICE_JOURNAL)
                if journal.keys() != {"udid", "name"}:
                    return False
                udid = journal["udid"]
                if not isinstance(udid, str) or not _UUID_RE.fullmatch(udid):
                    return False
            except FileNotFoundError:
                if not allow_intent:
                    return False
                journal, timestamp = _read_journal(directory, _DEVICE_INTENT)
                if journal.keys() != {"name"}:
                    return False
                intent_only = True
            name = journal["name"]
            if not isinstance(name, str) or not _DEVICE_NAME_RE.fullmatch(name):
                return False

            rc, stdout, _ = _run_simctl(["list", "devices", "-j"], timeout=SIMCTL_RECOVERY_TIMEOUT)
            if rc != 0:
                return False
            listing = json.loads(stdout)
            devices = listing.get("devices") if isinstance(listing, dict) else None
            if not isinstance(devices, dict) or any(not isinstance(group, list) for group in devices.values()):
                return False
            entries = [entry for group in devices.values() for entry in group if isinstance(entry, dict)]
            if intent_only:
                matches = [entry.get("udid") for entry in entries if entry.get("name") == name]
                if matches:
                    if (len(matches) != 1 or not isinstance(matches[0], str)
                            or not _UUID_RE.fullmatch(matches[0])
                            or not _destroy_device(matches[0], SIMCTL_RECOVERY_TIMEOUT)):
                        return False
                elif time.time() - timestamp < SIMCTL_CREATE_TIMEOUT + 5:
                    return False
            else:
                matches = [entry.get("name") for entry in entries if str(entry.get("udid")).upper() == udid.upper()]
                if (matches != [name] and not (allow_intent and not matches)) or (
                        matches and not _destroy_device(udid, SIMCTL_RECOVERY_TIMEOUT)):
                    return False
                os.unlink(_DEVICE_JOURNAL, dir_fd=directory)
            if allow_intent:
                try:
                    os.unlink(_DEVICE_INTENT, dir_fd=directory)
                except FileNotFoundError:
                    pass
            return _remove_recovered_scratch(directory)
    except (DeviceError, OSError, ValueError, RecursionError):
        return False


class Device:
    """Context manager owning a serialized, disposable, booted iOS Simulator."""

    def __init__(
        self,
        work: Path,
        cancelled: Optional[Callable[[], bool]] = None,
        *,
        lock_path: Optional[Path] = None,
        lock_timeout: float = LOCK_TIMEOUT,
        model: str = "iphone",
        journal_create: bool = False,
    ) -> None:
        self.work = Path(work).resolve()
        self._cancelled = cancelled
        self._lock_path = Path(lock_path) if lock_path is not None else _default_lock_path()
        self._lock_timeout = lock_timeout
        self._model = model
        self._journal_create = journal_create
        self._lock_fd: Optional[int] = None
        self._journaled = False
        self.udid: str = ""
        self.runtime_id = self.device_type_id = self.runtime_build = ""
        self._name = ""
        self._installed: set[str] = set()
        self.cleanup: str = "complete"

    def _acquire_lock(self) -> None:
        _check_cancelled(self._cancelled)
        deadline = time.monotonic() + self._lock_timeout
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = _open_lock_file(self._lock_path)
        try:
            self._wait_for_lock(fd, deadline)
        except BaseException:
            os.close(fd)
            raise
        self._lock_fd = fd

    def _wait_for_lock(self, fd: int, deadline: float) -> None:
        queue = self._lock_path.with_name(self._lock_path.name + ".queue")
        try:
            queue.mkdir(mode=0o700)
        except FileExistsError:
            pass
        with ExitStack() as cleanup:
            directory = os.open(queue, _DIRECTORY_FLAGS)
            cleanup.callback(os.close, directory)
            info = os.fstat(directory)
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise DeviceError("device lock queue must be private to the current user")
            guard = _open_lock_file("guard", dir_fd=directory)
            cleanup.callback(os.close, guard)
            ticket = None
            first_attempt = True
            while True:
                if self._cancelled is not None and self._cancelled():
                    raise InterruptedError("cancelled while waiting for device lock")
                remaining = deadline - time.monotonic()
                if not first_attempt and remaining <= 0:
                    raise DeviceError(f"timed out waiting for device lock after {self._lock_timeout}s")
                first_attempt = False
                if _try_file_lock(guard):
                    try:
                        names = sorted(name for name in os.listdir(directory) if _WAIT_TICKET_RE.fullmatch(name))
                        if ticket is None:
                            # The guard serializes registration. A random suffix
                            # keeps ticket cleanup safe even if a number is reused.
                            # Only a live waiter can advance the sequence. A stale
                            # or unrelated high-numbered file cannot overflow it.
                            latest = next((name for name in reversed(names)
                                           if _ticket_is_live(directory, name)), None)
                            number = int(latest.split("-")[1]) + 1 if latest else 0
                            if number >= 10**20:
                                raise DeviceError("device lock queue sequence exhausted")
                            ticket = f"wait-{number:020d}-{uuid.uuid4().hex}"
                            marker = os.open(ticket, _LOCK_FLAGS | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
                            cleanup.callback(os.close, marker)
                            cleanup.callback(_remove_ticket, directory, ticket, os.fstat(marker))
                            fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        if not any(_ticket_is_live(directory, name) for name in names if name < ticket):
                            if _try_file_lock(fd):
                                return
                    finally:
                        fcntl.flock(guard, fcntl.LOCK_UN)
                time.sleep(max(0, min(POLL_INTERVAL, deadline - time.monotonic())))

    def _release_lock(self) -> None:
        self.udid = ""
        self._name = ""
        self._journaled = False
        self._installed.clear()
        self._release_file_lock()

    def _release_file_lock(self) -> None:
        if self._lock_fd is not None:
            fd = self._lock_fd
            self._lock_fd = None
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass

    def __enter__(self) -> Device:
        if self._lock_fd is not None or self.udid:
            raise DeviceError("device lease is already active")
        self.cleanup = "complete"
        _check_cancelled(self._cancelled)
        self.work.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._acquire_lock()
        try:
            rc, stdout, stderr = _run_simctl(
                ["list", "-j"],
                timeout=SIMCTL_LIST_TIMEOUT,
                cancelled=self._cancelled,
            )
            if rc != 0:
                raise DeviceError(f"simctl list failed: {stderr.strip()}")
            try:
                data = json.loads(stdout)
            except json.JSONDecodeError as exc:
                raise DeviceError(f"invalid simctl list JSON: {exc}") from exc

            runtime_id, device_type_id = _select_runtime_and_device_type(data, self._model)
            self.runtime_id, self.device_type_id = runtime_id, device_type_id
            self.runtime_build = next((item.get("buildversion", "") for item in data.get("runtimes", [])
                                       if isinstance(item, dict) and item.get("identifier") == runtime_id), "")
            name = f"apploop-{uuid.uuid4().hex}"
            _check_cancelled(self._cancelled)
            if self._journal_create:
                _atomic_json(self.work / _DEVICE_INTENT, {"name": name})
            # Let bounded creation return the UDID before acting on cancellation.
            # Killing the client in flight can lose the identifier of a created device.
            rc, stdout, stderr = _run_simctl(
                ["create", name, device_type_id, runtime_id],
                timeout=SIMCTL_CREATE_TIMEOUT,
                cancelled=None,
            )
            if rc != 0:
                raise DeviceError(f"simctl create failed: {stderr.strip()}")

            udid = stdout.strip().splitlines()[-1].strip() if stdout.strip() else ""
            if not _UUID_RE.fullmatch(udid):
                raise DeviceError(f"simctl create returned invalid UDID: {udid!r}")
            self.udid = udid
            self._name = name
            _atomic_json(self.work / _DEVICE_JOURNAL, {"udid": udid, "name": name})
            self._journaled = True
            if self._journal_create:
                (self.work / _DEVICE_INTENT).unlink()
            _check_cancelled(self._cancelled)

            rc, _, stderr = _run_simctl(
                ["boot", self.udid],
                timeout=SIMCTL_BOOT_TIMEOUT,
                cancelled=self._cancelled,
            )
            if rc != 0:
                raise DeviceError(f"simctl boot failed: {stderr.strip()}")

            rc, _, stderr = _run_simctl(
                ["bootstatus", self.udid, "-b"],
                timeout=SIMCTL_BOOT_TIMEOUT,
                cancelled=self._cancelled,
            )
            if rc != 0:
                raise DeviceError(f"simctl bootstatus failed: {stderr.strip()}")

            return self
        except BaseException:
            self._cleanup_lease()
            raise

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._cleanup_lease()

    def _cleanup_lease(self) -> None:
        if not self.udid and self._lock_fd is None:
            return
        self.cleanup = "failed"
        try:
            if self.udid and not _destroy_device(self.udid, SIMCTL_CLEANUP_TIMEOUT):
                return
            if self._journaled:
                try:
                    (self.work / _DEVICE_JOURNAL).unlink(missing_ok=True)
                except OSError:
                    return
            self.cleanup = "complete"
        finally:
            self._release_lock()

    def _require_udid(self) -> str:
        if not self.udid:
            raise DeviceError("device is not booted")
        return self.udid

    def release_boot_lock(self) -> None:
        """Allow other cold boots after this lease's device is booted."""
        self._require_udid()
        self._release_file_lock()

    def verify_ownership(self) -> None:
        """Verify that this lease still has the matching private device journal."""
        _check_cancelled(self._cancelled)
        udid = self._require_udid()
        try:
            directory = os.open(self.work, _DIRECTORY_FLAGS)
            try:
                info = os.fstat(directory)
                if info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise ValueError("Invalid device journal directory.")
                journal, _ = _read_journal(directory, _DEVICE_JOURNAL)
            finally:
                os.close(directory)
        except (OSError, ValueError, RecursionError):
            raise DeviceError("Simulator ownership could not be established.") from None
        if journal != {"udid": udid, "name": self._name} or not self._journaled:
            raise DeviceError("Simulator ownership could not be established.")

    def install(self, app: Path, bundle: str) -> Path:
        """Install .app bundle onto the disposable simulator and return its Documents directory."""
        _check_cancelled(self._cancelled)
        udid = self._require_udid()
        valid_bundle = _validate_bundle(bundle)
        app_path = Path(app).resolve()
        if not app_path.is_dir() or app_path.suffix != ".app":
            raise ValueError(f"invalid .app bundle path: {app}")

        try:
            with (app_path / "Info.plist").open("rb") as info:
                metadata = plistlib.load(info)
        except (OSError, ValueError, plistlib.InvalidFileException) as exc:
            raise ValueError("App bundle has no readable Info.plist.") from exc
        if not isinstance(metadata, dict) or metadata.get("CFBundleIdentifier") != valid_bundle:
            raise ValueError("Bundle identifier does not match the app's Info.plist.")

        rc, _, stderr = _run_simctl(
            ["install", udid, str(app_path)],
            timeout=SIMCTL_INSTALL_TIMEOUT,
            cancelled=self._cancelled,
        )
        if rc != 0:
            raise DeviceError(f"simctl install failed: {stderr.strip()}")

        self._installed.add(valid_bundle)
        docs = self.data_container(valid_bundle) / "Documents"
        docs.mkdir(parents=True, exist_ok=True)
        return docs

    def data_container(self, bundle: str) -> Path:
        """Resolve the data container of an app installed by this lease."""
        _check_cancelled(self._cancelled)
        udid = self._require_udid()
        valid_bundle = _validate_bundle(bundle)
        if valid_bundle not in self._installed:
            raise DeviceError("app was not installed by this device lease")
        rc, stdout, stderr = _run_simctl(
            ["get_app_container", udid, valid_bundle, "data"],
            timeout=SIMCTL_IO_TIMEOUT,
            cancelled=self._cancelled,
        )
        if rc != 0 or not stdout.strip():
            raise DeviceError(f"simctl get_app_container failed: {stderr.strip()}")

        return Path(stdout.strip())

    def launch(self, bundle: str, env: dict[str, str], dylibs: list[Path], *, wait_for_debugger=False) -> int:
        """Launch installed app with SIMCTL_CHILD_* env and optional injected dylibs, returning PID."""
        _check_cancelled(self._cancelled)
        udid = self._require_udid()
        valid_bundle = _validate_bundle(bundle)

        child_env = {key: value for key, value in os.environ.items()
                     if not key.startswith("SIMCTL_CHILD_")}
        for key, value in (env or {}).items():
            if not isinstance(key, str) or not _ENV_KEY_RE.match(key):
                raise ValueError(f"invalid environment variable name: {key!r}")
            child_env[f"SIMCTL_CHILD_{key}"] = str(value)

        if dylibs:
            resolved_dylibs = []
            for dylib in dylibs:
                p = Path(dylib).resolve()
                if not p.is_file():
                    raise ValueError(f"dylib not found: {dylib}")
                resolved_dylibs.append(str(p))
            child_env["SIMCTL_CHILD_DYLD_INSERT_LIBRARIES"] = ":".join(resolved_dylibs)

        if valid_bundle not in self._installed:
            raise DeviceError("app was not installed by this device lease")

        rc, stdout, stderr = _run_simctl(
            ["launch", *(["--wait-for-debugger"] if wait_for_debugger else []), udid, valid_bundle],
            timeout=SIMCTL_LAUNCH_TIMEOUT,
            cancelled=self._cancelled,
            env=child_env,
        )
        if rc != 0:
            raise DeviceError(f"simctl launch failed: {stderr.strip()}")

        match = _LAUNCH_PID_RE.search(stdout.strip())
        if not match:
            raise DeviceError(f"could not parse PID from simctl launch output: {stdout!r}")
        return int(match.group(1))

    def screenshot(self, output: Path) -> None:
        """Capture a screenshot of the disposable simulator."""
        _check_cancelled(self._cancelled)
        udid = self._require_udid()
        out_path = Path(output).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        rc, _, stderr = _run_simctl(
            ["io", udid, "screenshot", str(out_path)],
            timeout=SIMCTL_IO_TIMEOUT,
            cancelled=self._cancelled,
        )
        if rc != 0:
            raise DeviceError(f"simctl screenshot failed: {stderr.strip()}")

    def terminate(self, bundle: str, *, strict: bool = False) -> None:
        """Terminate a running app on the disposable simulator."""
        _check_cancelled(self._cancelled)
        udid = self._require_udid()
        valid_bundle = _validate_bundle(bundle)
        if valid_bundle not in self._installed:
            raise DeviceError("app was not installed by this device lease")
        rc, _, stderr = _run_simctl(
            ["terminate", udid, valid_bundle],
            timeout=SIMCTL_IO_TIMEOUT,
            cancelled=self._cancelled,
        )
        if strict and rc != 0:
            raise DeviceError(f"simctl terminate failed: {stderr.strip()}")
