"""Private, durable leases for emulators started by this project."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import uuid

from .android_wire import adb, android_env, command, sdk_tool
from .extension_api import Fault


AVD = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
SERIAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,127}")
_LEASE_ID = re.compile(r"[a-f0-9]{32}")
_EMULATOR_SERIAL = re.compile(r"emulator-([0-9]{4})")
_CHILDREN = {}


def devices(*, timeout=10):
    status, output = adb("devices", "-l", timeout=timeout)
    if status or b"List of devices attached" not in output:
        raise Fault("ANDROID_ADB_UNAVAILABLE", "ADB could not list local Android devices.", 3)
    result = []
    for line in output.decode("utf-8", errors="replace").splitlines():
        parts = line.split()
        if len(parts) < 2 or line.startswith("List of devices attached") or not SERIAL.fullmatch(parts[0]):
            continue
        serial, state = parts[:2]
        if state not in {"device", "offline", "unauthorized", "recovery", "sideload", "bootloader"}:
            state = "unavailable"
        kind = "emulator" if _EMULATOR_SERIAL.fullmatch(serial) else "device"
        result.append({"serial": serial, "state": state, "kind": kind})
    return result


def avds():
    status, output = command([sdk_tool("emulator"), "-list-avds"])
    if status:
        raise Fault("ANDROID_AVD_UNAVAILABLE", "The Android emulator could not list AVDs.", 3)
    names = output.decode("utf-8", errors="replace").splitlines()
    return sorted({name for name in names if AVD.fullmatch(name)})


@contextmanager
def _reserve_port():
    """Keep the console pair reserved until the emulator owns it or boot has failed."""
    # Different projects and Studio demos may have unrelated state roots. The
    # emulator cannot inherit the probe sockets, so hold a per-pair flock across
    # the handoff. Never unlink a lock that another launcher may already have open.
    root = Path.home() / "Library" / "Caches" / "TouchRig" / "android-ports"
    busy = {device["serial"] for device in devices()}
    for port in range(5554, 5682, 2):
        if f"emulator-{port}" in busy:
            continue
        path = root / str(port)
        try:
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            raise Fault("ANDROID_EMULATOR_START_FAILED", "Cannot open the emulator port lock.", 4) from None
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            with socket.socket() as console, socket.socket() as transport:
                try:
                    console.bind(("127.0.0.1", port))
                    transport.bind(("127.0.0.1", port + 1))
                except OSError:
                    continue
            yield port
            return
        finally:
            os.close(fd)
    raise Fault("ANDROID_EMULATOR_CAPACITY", "No Android emulator port pair is available.", 3)


def _ini(path):
    with path.open("r", encoding="utf-8") as stream:
        contents = stream.read(128 * 1024 + 1)
    if len(contents) > 128 * 1024:
        raise ValueError
    return dict(line.partition("=")[::2] for line in contents.splitlines()
                if "=" in line and not line.startswith(("#", ";")))


def _prepare_profile(avd, data):
    """Copy profile settings into the lease without copying user data or saved state."""
    env = android_env()
    user_home = Path(env.get("ANDROID_USER_HOME") or Path.home() / ".android").expanduser()
    emulator_home = Path(env.get("ANDROID_EMULATOR_HOME") or user_home).expanduser()
    locations = [emulator_home / "avd", user_home / "avd", Path.home() / ".android" / "avd"]
    if env.get("ANDROID_AVD_HOME"):
        locations.insert(0, Path(env["ANDROID_AVD_HOME"]).expanduser())
    if env.get("ANDROID_SDK_HOME"):
        locations.append(Path(env["ANDROID_SDK_HOME"]).expanduser() / ".android" / "avd")
    metadata = next((root / f"{avd}.ini" for root in locations if (root / f"{avd}.ini").is_file()), None)
    try:
        if metadata is None:
            raise ValueError
        source = _ini(metadata)
        content = Path(source.get("path", ""))
        if not content.is_absolute() or not (content / "config.ini").is_file():
            relative = Path(source.get("path.rel", ""))
            if not relative.parts or relative.is_absolute():
                raise ValueError
            content = metadata.parent.parent / relative
        config = _ini(content / "config.ini")
        if not config.get("image.sysdir.1"):
            raise ValueError
        # Keep Studio's hardware and SDK image settings, dropping external writable paths.
        config = {key: value for key, value in config.items() if (
            not key.lower().endswith(("path", "initpath")) or key == "skin.path"
        )}
        target = source.get("target", "")
        if "\n" in str(data) or "\r" in str(data):
            raise ValueError
        (data / "config.ini").write_text("".join(f"{key}={value}\n" for key, value in config.items()),
                                         encoding="utf-8")
        (data.parent / f"{avd}.ini").write_text(
            f"avd.ini.encoding=UTF-8\npath={data}\ntarget={target}\n", encoding="utf-8")
    except (OSError, ValueError):
        raise Fault("ANDROID_AVD_CONFIG_UNAVAILABLE", "Android AVD profile could not be copied.", 3) from None
    env["ANDROID_AVD_HOME"] = str(data.parent)
    return env


class Leases:
    def __init__(self, home):
        self.root = Path(home).resolve() / "android" / "leases"

    @contextmanager
    def lock(self, lease_id=None):
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.root / ".lock" if lease_id is None else self._path(lease_id)
        # Use the lease directory itself for per-lease locks, so stop removes all lease files.
        try:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY) if lease_id else os.open(
                path, os.O_CREAT | os.O_RDWR, 0o600)
        except FileNotFoundError:
            raise Fault("ANDROID_LEASE_UNKNOWN", "Android emulator lease was not found.", 3) from None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _path(self, lease_id):
        if not isinstance(lease_id, str) or not _LEASE_ID.fullmatch(lease_id):
            raise Fault("INVALID_ARGUMENTS", "Invalid Android emulator lease ID.", 2)
        return self.root / lease_id

    def _data(self, lease_id):
        return self._path(lease_id) / "data"

    def _load(self, lease_id):
        path = self._path(lease_id)
        try:
            receipt = json.loads((path / "lease.json").read_text())
        except (OSError, ValueError):
            raise Fault("ANDROID_LEASE_UNKNOWN", "Android emulator lease was not found.", 3) from None
        serial = receipt.get("serial") if isinstance(receipt, dict) else None
        match = _EMULATOR_SERIAL.fullmatch(serial) if isinstance(serial, str) else None
        if (not match or receipt.get("leaseId") != lease_id
                or not isinstance(receipt.get("avd"), str) or not AVD.fullmatch(receipt["avd"])
                or not 5554 <= int(match[1]) < 5682 or int(match[1]) % 2
                or type(receipt.get("pid")) is not int or receipt["pid"] < 2):
            raise Fault("ANDROID_LEASE_UNKNOWN", "Android emulator lease is invalid.", 3)
        return receipt

    def _record(self, receipt):
        path = self._path(receipt["leaseId"])
        with tempfile.NamedTemporaryFile(mode="w", dir=path, delete=False) as handle:
            pending = Path(handle.name)
            try:
                json.dump(receipt, handle)
                handle.flush()
                os.fsync(handle.fileno())
                pending.replace(path / "lease.json")
            finally:
                pending.unlink(missing_ok=True)

    def _process_state(self, receipt, *, timeout=3):
        status, output = command(
            ["/bin/ps", "-ww", "-p", str(receipt["pid"]), "-o", "state=", "-o", "command="],
            timeout=timeout,
        )
        if status == 1 or output.lstrip().startswith(b"Z"):
            return "gone"
        if status:
            return "unknown"
        marker = os.fsencode(f" -datadir {self._data(receipt['leaseId'])} ")
        port_argument = f" -port {_EMULATOR_SERIAL.fullmatch(receipt['serial'])[1]} ".encode()
        return "owned" if marker in output and port_argument in output else "unknown"

    def _owns_console(self, receipt, *, timeout=3):
        port = _EMULATOR_SERIAL.fullmatch(receipt["serial"])[1]
        status, output = command(
            ["/usr/sbin/lsof", "-a", "-p", str(receipt["pid"]), f"-iTCP:{port}",
             "-sTCP:LISTEN", "-Fp"], timeout=timeout,
        )
        return status == 0 and f"p{receipt['pid']}\n".encode() in output

    def _public(self, receipt):
        return {"platform": "android", "kind": "emulator", **{
            key: receipt[key] for key in ("leaseId", "avd", "serial")
        }}

    def discover(self):
        # Report lease IDs for current project processes, including recovery after a client disconnect.
        result = devices()
        if not self.root.is_dir():
            return result
        indexed = {device["serial"]: device for device in result}
        for entry in self.root.iterdir():
            if not _LEASE_ID.fullmatch(entry.name):
                continue
            try:
                receipt = self._load(entry.name)
                device = indexed.get(receipt["serial"])
                if device and self._process_state(receipt) == "owned" and self._owns_console(receipt):
                    device["leaseId"] = receipt["leaseId"]
            except (Fault, OSError):
                continue
        return result

    @contextmanager
    def target(self, serial, lease_id, allow_device):
        if lease_id is None:
            if allow_device is not True:
                raise Fault("ANDROID_DEVICE_CONSENT_REQUIRED",
                            "Pass allowDevice=true to access an existing Android device.", 3)
            yield
            return
        with self.lock(lease_id):
            receipt = self._load(lease_id)
            if (receipt["serial"] != serial or self._process_state(receipt) != "owned"
                    or not self._owns_console(receipt)):
                raise Fault("ANDROID_LEASE_MISMATCH", "The Android lease does not own this running target.", 3)
            yield

    def start(self, avd, timeout):
        if avd not in avds():
            raise Fault("ANDROID_AVD_UNKNOWN", "The requested Android AVD is unavailable.", 3)
        with self.lock(), _reserve_port() as port:
            return self._start(avd, timeout, port)

    def _start(self, avd, timeout, port):
        emulator = sdk_tool("emulator")
        lease_id = uuid.uuid4().hex
        data = self._data(lease_id)
        data.parent.mkdir(mode=0o700)
        data.mkdir(mode=0o700)
        with self.lock(lease_id):
            return self._boot(emulator, avd, port, lease_id, data, timeout)

    def _boot(self, emulator, avd, port, lease_id, data, timeout):
        receipt = {"leaseId": lease_id, "avd": avd, "serial": f"emulator-{port}"}
        argv = [emulator, "-avd", avd, "-datadir", str(data), "-port", str(port),
                "-read-only", "-no-snapshot", "-no-snapshot-save", "-no-window", "-no-audio",
                "-camera-back", "none", "-camera-front", "none", "-sdcard", str(data / "sdcard.img")]
        child = None
        try:
            env = _prepare_profile(avd, data)
            child = subprocess.Popen(argv, env=env, start_new_session=True,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
            receipt["pid"] = child.pid
            self._record(receipt)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if child.poll() is not None:
                    raise Fault("ANDROID_EMULATOR_START_FAILED", "Android emulator exited during startup.", 4)
                try:
                    if self._booted(receipt, deadline):
                        _CHILDREN[lease_id] = child
                        return self._public(receipt)
                except Fault as error:
                    if error.code not in {"ANDROID_COMMAND_TIMEOUT", "ANDROID_ADB_UNAVAILABLE"}:
                        raise
                time.sleep(max(0, min(0.5, deadline - time.monotonic())))
            raise Fault("ANDROID_BOOT_TIMEOUT", "Android emulator did not finish booting in time.", 3)
        except BaseException as error:
            try:
                if child is not None and child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait(timeout=3)
            finally:
                if child is None or child.poll() is not None:
                    shutil.rmtree(data.parent)
            if isinstance(error, OSError):
                raise Fault("ANDROID_EMULATOR_START_FAILED", "Android emulator could not start.", 4) from None
            raise

    def _booted(self, receipt, deadline):
        def remaining():
            return max(0, min(3, deadline - time.monotonic()))
        if not self._owns_console(receipt, timeout=remaining()):
            return False
        serial = receipt["serial"]
        if not any(d["serial"] == serial and d["state"] == "device" for d in devices(timeout=remaining())):
            return False
        status, output = adb("shell", "getprop", "sys.boot_completed", serial=serial, timeout=remaining())
        return status == 0 and output.strip() == b"1"

    def stop(self, lease_id):
        with self.lock(lease_id):
            receipt = self._load(lease_id)
            # A new connection cannot race the last sweep on this lease.
            from .android_stream import stop_lease
            stop_lease(self, receipt)
            for sig in (signal.SIGTERM, signal.SIGKILL):
                state = self._process_state(receipt)
                if state == "gone":
                    break
                if state != "owned":
                    raise Fault("ANDROID_EMULATOR_OWNERSHIP_UNKNOWN",
                                "Could not confirm ownership of the emulator process.", 3)
                try:
                    os.kill(receipt["pid"], sig)
                except ProcessLookupError:
                    break
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    if self._process_state(receipt) == "gone":
                        break
                    time.sleep(0.1)
            else:
                if self._process_state(receipt) != "gone":
                    raise Fault("ANDROID_EMULATOR_STOP_FAILED", "The owned emulator did not exit.", 4)
            child = _CHILDREN.pop(lease_id, None)
            if child is not None:
                child.wait(timeout=3)
            shutil.rmtree(self._path(lease_id))
            return {**self._public(receipt), "stopped": True, "cleanup": "complete"}
