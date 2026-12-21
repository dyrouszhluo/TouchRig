"""Validation, protected files, and local transport for detached sessions."""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path

from .ui_checks import LAYOUT_CHECKS

SESSION_ID = re.compile(r"[0-9a-f]{32}")
DIGEST = re.compile(r"[0-9a-f]{64}")
LIVE_STATES = {"starting", "running", "stopping"}
REQUEST_LIMIT = 512 * 1024
PREVIEW_LIMIT = 24 * 1024 * 1024
MEDIA_DEFAULTS = {
    "camera": "off", "microphone": "off", "allowDevice": False,
    "duration": 60, "fps": 8, "tone": 440, "seed": 1,
}
START_DEFAULTS = {
    **MEDIA_DEFAULTS, "demo": False, "model": "iphone", "ttl": 1200, "allowPreview": False,
}
REQUIRED = {
    "devices": set(), "list": set(), "start": {"requestId"},
    "preview": {"sessionId", "allowPreview"},
    "status": {"sessionId"}, "events": {"sessionId"}, "stop": {"sessionId"},
    "source": {"sessionId", "requestId", "camera", "microphone"},
    "pencil": {"sessionId", "requestId", "action"},
    "stream": {"sessionId", "operation"},
    "debug": {"sessionId", "operation"}, "timeline": {"sessionId", "operation"},
    "runtime": {"sessionId", "requestId", "operation"},
    "gatt": {"sessionId", "requestId", "operation"},
    "gallery": {"sessionId", "requestId", "asset"},
    "tap": {"sessionId", "requestId", "target"}, "snapshot": {"sessionId"},
}
OPTIONAL = {
    "timeline": {"after", "limit", "actionId"}, "debug": {"params", "requestId"},
    "stream": {"after", "limit", "timeoutMs", "processInstance", "where"},
    "snapshot": {"target", "check"},
    "runtime": {"params"}, "gatt": {"params"},
    "start": set(START_DEFAULTS) | {"name", "path", "scheme", "debug", "breakpoints", "stopOnEntry"},
    "source": set(MEDIA_DEFAULTS), "events": {"after"}, "pencil": {"points"},
}
INTS = {"ttl": (60, 7200), "duration": (1, 300), "fps": (1, 24), "tone": (80, 2000),
        "seed": (0, 9999), "after": (0, 2**53 - 1)}
BOOLEANS = {"demo", "allowPreview", "allowDevice", "debug", "stopOnEntry"}
CHOICES = {"check": tuple(sorted(LAYOUT_CHECKS)), "model": ("iphone", "ipad"), "camera": ("off", "synthetic", "device"),
           "microphone": ("off", "synthetic", "device"),
           "action": ("stroke", "clear", "undo", "status")}
STRINGS = {"asset": 512, "requestId": 128, "name": 80, "path": 1024, "scheme": 128, "target": 256}
POINT_RANGES = {"x": 1, "y": 1, "force": 1, "altitude": math.pi / 2,
                "azimuth": 2 * math.pi, "time": float("inf")}
IDENTIFIER = re.compile(r"[A-Za-z0-9_. -]{1,256}")
COUNTERS = ("generation", "videoFrames", "audioPackets", "videoDelivered", "audioDelivered",
            "videoDropped", "audioDropped", "audioReceived", "audioHostDropped",
            "audioQueueDropped", "audioDisconnectDropped", "audioDeliveryDropped")
DELIVERY_LAYERS = {
    "videoLayer": ("AVCaptureVideoDataOutputDelegate", "AVCaptureVideoPreviewLayer"),
    "audioLayer": ("AVCaptureAudioDataOutputDelegate",),
}
MEDIA_FIELDS = {*COUNTERS, *DELIVERY_LAYERS, "camera", "microphone", "active", "videoReady", "audioReady",
                "fps", "seed", "tone", "startedAt", "endsAt", "error"}

# Only these producer codes may cross the session boundary. Messages are local
# constants: producer stderr and device names can contain private information.
MEDIA_MESSAGES = {
    "PERMISSION_DENIED": "Device access was denied. Allow camera or microphone access in System Settings.",
    "PERMISSION_TIMEOUT": "Device permission timed out. Respond to the permission prompt and retry.",
    "DEVICE_UNAVAILABLE": "A selected device is unavailable. Check that it is connected and enabled.",
    "DEVICE_BUSY": "A selected device is in use. Close other capture sessions and retry.",
    "CAPTURE_START_TIMEOUT": "Device capture did not start in time. Check the device and retry.",
    "CAPTURE_START_FAILED": "Device capture could not start. Check the device and retry.",
    "CAPTURE_CONFIGURATION_FAILED": "Device capture could not be configured. Check the device and retry.",
    "CAPTURE_RUNTIME_ERROR": "Device capture failed while running. Check the device and retry.",
    "CAPTURE_STALLED": "Device capture stopped producing media. Check the device and retry.",
    "CAMERA_FRAME_FAILED": "A camera frame could not be read. Check the camera and retry.",
    "MICROPHONE_FORMAT_FAILED": "The microphone format could not be read. Check the microphone and retry.",
    "MICROPHONE_FRAME_FAILED": "Microphone samples could not be read. Check the microphone and retry.",
    "MICROPHONE_CONVERSION_FAILED": "Microphone audio could not be converted. Check the input format and retry.",
    "STREAM_NOT_CONNECTED": "The simulator media plugin did not connect. Check the app's media subscription.",
    "STREAM_DISCONNECTED": "The simulator media plugin disconnected. Reconnect the app's media subscription.",
    "MEDIA_NOT_READY": "The app is not subscribing to the selected media inputs. Check its subscriptions.",
    "MEDIA_RECEIPTS_INCOMPLETE": "The app did not confirm all media records in time. Check delegate latency.",
    "MEDIA_NOT_DELIVERED": "The app did not receive all selected media types. Check its subscriptions.",
    "LIVE_HOST_TIMEOUT": "The input process timed out. Check host load and device permissions, then retry.",
    "LIVE_HOST_FAILED": "The live host failed. Check device availability and retry.",
    "INVALID_STREAM_FRAME": "The live host produced an invalid media record. Restart the session.",
    "STREAM_WRITE_FAILED": "The media plugin stopped receiving frames. Check the app's subscription.",
    "STDOUT_FAILED": "The live host could not write media. Restart the session.",
    "STDOUT_STALLED": "The live host output stalled. Restart the session.",
    "SOURCE_UNAVAILABLE": "The requested media source is unavailable. Check the source and retry.",
    "MEDIA_ERROR": "The requested media source failed to deliver.",
}


class SessionError(Exception):
    def __init__(self, code: str, message: str, exit_code: int = 2, *, crash=None):
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.crash = crash

    def public(self):
        result = {"code": self.code, "message": str(self)}
        if self.crash is not None:
            result["crash"] = self.crash
        return result


def ok(**fields):
    return {"ok": True, "exitCode": 0, **fields}


def failure(error: SessionError):
    return {"error": error.public(), "exitCode": error.exit_code}


def invalid(key):
    return SessionError("INVALID_ARGUMENTS", f"Invalid value for {key}.")


def finite(value):
    return (type(value) is int and abs(value) <= 2**53 - 1
            or type(value) is float and math.isfinite(value))


def validate_points(points):
    if type(points) is not list or not 1 <= len(points) <= 2048:
        raise invalid("points")
    normalized = []
    phases = []
    last = -1
    for point in points:
        if type(point) is not dict or point.keys() != POINT_RANGES.keys() | {"phase"}:
            raise invalid("points")
        values = {}
        for field, upper in POINT_RANGES.items():
            value = point[field]
            if not finite(value) or not 0 <= value <= upper:
                raise invalid("points")
            values[field] = float(value)
        if values["time"] < last:
            raise invalid("points")
        last = values["time"]
        phases.append(point["phase"])
        normalized.append({**values, "phase": point["phase"]})
    if phases[0] == "down":
        valid = len(phases) >= 2 and phases[-1] in ("up", "cancel") and all(
            phase == "move" for phase in phases[1:-1])
    else:
        valid = all(phase == "hover" for phase in phases[:-1]) and phases[-1] in ("hover", "hoverEnd")
    if not valid:
        raise invalid("points")
    return normalized


def validate(action, args):
    if type(action) is not str or action not in REQUIRED:
        raise SessionError("UNKNOWN_ACTION", "Unknown session action.")
    required = REQUIRED[action]
    if type(args) is not dict or not required <= args.keys() <= required | OPTIONAL.get(action, set()):
        raise SessionError("INVALID_ARGUMENTS", "Missing or unsupported session arguments.")
    defaults = {"start": START_DEFAULTS, "source": MEDIA_DEFAULTS, "events": {"after": 0}}
    result = {**defaults.get(action, {}), **args}
    for key, value in result.items():
        if key in INTS:
            lo, hi = INTS[key]
            valid = type(value) is int and lo <= value <= hi
        elif key in BOOLEANS:
            valid = type(value) is bool
        elif key in CHOICES:
            valid = type(value) is str and value in CHOICES[key]
        elif key == "sessionId":
            valid = type(value) is str and SESSION_ID.fullmatch(value)
        elif key in STRINGS:
            valid = (type(value) is str and bool(value.strip()) and len(value) <= STRINGS[key]
                     and all(character.isprintable() for character in value))
        else:
            continue
        if not valid:
            raise invalid(key)
    if action == "timeline":
        from .trace_tools import options
        options(result)
    if action == "debug":
        from .debug_session import validate as check_debug
        result["params"] = check_debug(result)
    if action == "start" and ({"debug", "stopOnEntry", "breakpoints"} & args.keys()):
        from .debug_session import startup
        startup(result)
    if action == "stream":
        from .stream_query import validate_query
        validate_query(result)
    if action == "snapshot" and ("check" in result) != ("target" in result):
        raise invalid("check and target")
    if action in ("runtime", "gatt"):
        from .runtime_contract import validate_params
        result["params"] = validate_params(action, result["operation"], result.get("params", {}))
    if action in ("start", "source"):
        if "device" in (result["camera"], result["microphone"]) and not result["allowDevice"]:
            raise SessionError("DEVICE_CONSENT_REQUIRED", "Physical input requires allowDevice.", 3)
    if action == "start":
        if result["demo"] and ("path" in result or "scheme" in result):
            raise invalid("demo target")
        if "path" in result:
            path = Path(result["path"])
            if path.is_absolute() or ".." in path.parts or path.suffix not in (".xcodeproj", ".xcworkspace"):
                raise invalid("path")
            result["path"] = path.as_posix()
        if "scheme" in result and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._ -]*", result["scheme"]):
            raise invalid("scheme")
        if "name" in result and not all(c.isalnum() or c in " ._()-" for c in result["name"]):
            raise invalid("name")
    if action == "pencil":
        if result["action"] == "stroke":
            result["points"] = validate_points(result.get("points"))
        elif "points" in result:
            raise invalid("points")
    return result


def initial_media(options):
    return {**{key: options[key] for key in ("camera", "microphone", "fps", "seed", "tone")},
            **dict.fromkeys(COUNTERS, 0), "active": False, "videoReady": False,
            "audioReady": False, "startedAt": 0, "endsAt": 0}


def safe_media(raw, previous):
    result = dict(previous)
    result.pop("error", None)
    for layer in DELIVERY_LAYERS:
        result.pop(layer, None)
    for key in MEDIA_FIELDS - {"error"}:
        value = raw.get(key)
        if key in DELIVERY_LAYERS:
            valid = type(value) is str and value in DELIVERY_LAYERS[key]
        elif key in CHOICES:
            valid = value in CHOICES[key]
        elif key in ("active", "videoReady", "audioReady"):
            valid = type(value) is bool
        elif key in ("startedAt", "endsAt"):
            valid = finite(value) and value >= 0
        else:
            valid = type(value) is int and 0 <= value <= 2**53 - 1
        if valid:
            result[key] = value
    error = raw.get("error")
    if isinstance(error, dict):
        code = error.get("code")
        code = code.upper() if type(code) is str and re.fullmatch(r"[A-Za-z_]{1,64}", code) else "MEDIA_ERROR"
        if code not in MEDIA_MESSAGES:
            code = "MEDIA_ERROR"
        result["error"] = {"code": code, "message": MEDIA_MESSAGES[code]}
    return result


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def private_directory(path, create=False):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    meta = path.lstat()
    if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
        raise SessionError("UNSAFE_STORAGE", "AppLoop session storage is not private.", 3)
    return path


def open_private(path, flags=os.O_RDONLY):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    meta = os.fstat(fd)
    if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid()
            or meta.st_mode & 0o077 or meta.st_nlink != 1):
        os.close(fd)
        raise SessionError("UNSAFE_STORAGE", "AppLoop session storage is not private.", 3)
    return fd


@contextmanager
def lease(path, *, nonblocking=False):
    fd = open_private(path, os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
        yield fd
    finally:
        # The detached worker inherits the same open file description.
        os.close(fd)


def read_json(path, max_bytes=REQUEST_LIMIT, *, private=True):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = open_private(path) if private else os.open(path, flags)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        meta = os.fstat(stream.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_size > max_bytes:
            return None
        try:
            value = json.loads(stream.read(max_bytes + 1))
        except (ValueError, RecursionError):
            return None
        return value if isinstance(value, dict) else None
