"""Read-only timeline queries for live workers and retained project incidents."""
import os
import stat

from .android import _match, _target_tool
from .android_emulator import SERIAL
from .android_ui import PACKAGE
from .extension_api import Fault
from .session_protocol import SESSION_ID, SessionError, invalid, private_directory


OPERATIONS = ("list", "explain", "incident")
FIELDS = {
    "operation": {"type": "string", "enum": list(OPERATIONS)},
    "actionId": {"type": "string", "pattern": "^[a-f0-9]{32}$"},
    "after": {"type": "integer", "minimum": 0, "maximum": 2**53 - 1},
    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
}
DESCRIPTION = ("Read recent actions, SDK changes or a retained incident. Use explain with an actionId, "
               "distinguish inferred links from explicit evidence, and check missing/gap before drawing conclusions.")
TOOLS = [
    _target_tool("timeline", DESCRIPTION, {"package": {"type": "string", "minLength": 1}, **FIELDS},
                 ("package", "operation"))
]


def options(args):
    op = args.get("operation")
    if op not in OPERATIONS:
        raise invalid("operation")
    if op == "explain":
        if type(args.get("actionId")) is not str or not SESSION_ID.fullmatch(args["actionId"]):
            raise invalid("actionId")
        if "after" in args or "limit" in args:
            raise invalid("explain")
    elif "actionId" in args:
        raise invalid("actionId")
    for key in ("after", "limit"):
        if key in args:
            value = args[key]
            if type(value) is not int or not FIELDS[key]["minimum"] <= value <= FIELDS[key]["maximum"]:
                raise invalid(key)
    return {k: args[k] for k in ("after", "limit", "actionId") if k in args}


def read(directory, args, live=None):
    from .timeline import read as stored
    query = options(args)
    if live is not None:
        return live.query(args["operation"], query)
    return stored(directory, args["operation"], query)


def handle(name, args, project, home):
    from .android_stream import _contact, _directory
    opts = options(args)
    serial = _match(args.get("serial"), SERIAL, "device serial")
    package = _match(args.get("package"), PACKAGE, "package name")
    lease = args.get("leaseId")
    if lease is None and args.get("allowDevice") is not True:
        raise Fault("ANDROID_DEVICE_CONSENT_REQUIRED", "Select the device or its project lease.", 3)
    if lease is not None and (type(lease) is not str or not SESSION_ID.fullmatch(lease)):
        raise invalid("leaseId")
    folder = _directory(home, serial, package, lease)
    if not folder.is_dir():
        raise Fault("TIMELINE_NOT_FOUND", "This project has no timeline for that device and package.", 3)
    # The common Android directory may predate stream support (0755). Stream
    # records live below a mandatory 0700 boundary. Reject links and writers.
    ancestor = folder.parent.parent.lstat()
    if not stat.S_ISDIR(ancestor.st_mode) or ancestor.st_uid != os.getuid() or ancestor.st_mode & 0o022:
        raise SessionError("UNSAFE_STORAGE", "The Android directory is not owned by this user.", 3)
    private_directory(folder.parent)
    private_directory(folder)
    identity = {"platform": "android", "serial": serial, "package": package}
    if (folder / ".endpoint").is_file():
        try:
            result = _contact(folder, "timeline", {"operation": args["operation"], **opts})
            return {**identity, **result}
        except SessionError as error:
            if error.code != "SESSION_UNAVAILABLE":
                raise
    return {**identity, **read(folder, args)}


def target_trace(home, serial, package, lease_id, event, **args):
    """Correlate a selected package's UI operation with its already connected worker."""
    from .android_stream import _contact, _directory
    folder = _directory(home, serial, package, lease_id)
    if not (folder / ".endpoint").is_file():
        return {}
    try:
        return _contact(private_directory(folder), event, args)
    except (Fault, SessionError, OSError):
        # Control is never retried to repair optional telemetry.
        return {"traceUnavailable": True}
