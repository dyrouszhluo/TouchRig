"""Mac-hosted Android targets for AppLoop."""

from contextlib import contextmanager
from pathlib import Path
import re
import time

from .android_emulator import AVD, SERIAL, Leases, avds, devices
from .android_ui import PACKAGE, RESOURCE_ID, hierarchy, preview
from .android_wire import adb
from .extension_api import Fault, tool


_STRING = {"type": "string", "minLength": 1}
_BOOLEAN = {"type": "boolean"}
_TARGET = {"serial": _STRING, "leaseId": _STRING, "allowDevice": _BOOLEAN}
_QUERY = {"resourceId": _STRING, "present": {"type": "boolean", "default": True}}
_COMPONENT = re.compile(rf"{PACKAGE}/\.?[A-Za-z_][A-Za-z0-9_.$]*")


def _timeout(maximum, default):
    return {"type": "integer", "minimum": 1, "maximum": maximum, "default": default}


def _target_tool(name, description, extra=None, required=()):
    return tool(f"android_{name}", description, {**_TARGET, **(extra or {})}, ("serial", *required))


TOOLS = [
    tool("android_devices", "List Android targets visible to the local ADB server.", {}),
    tool("android_avds", "List available Android Emulator profiles.", {}),
    tool("android_emulator_start", "Boot a disposable headless Android emulator.",
         {"avd": _STRING, "timeoutSeconds": _timeout(600, 180)}, ("avd",)),
    tool("android_emulator_stop", "Stop an Android emulator owned by this project.",
         {"leaseId": _STRING}, ("leaseId",)),
    _target_tool("install", "Install a project APK on the selected Android target.", {"apk": _STRING}, ("apk",)),
    _target_tool("start", "Start an explicit Android activity.",
                 {"component": _STRING, "runtime": _BOOLEAN, "stream": _BOOLEAN}, ("component",)),
    _target_tool("stop", "Force-stop an explicit Android package.", {"package": _STRING}, ("package",)),
    _target_tool("snapshot", "Return the Android UI hierarchy with text and content descriptions removed.",
                 {"package": _STRING}),
    _target_tool("tap", "Tap the center of a unique Android UI resource ID.", {"resourceId": _STRING}, ("resourceId",)),
    _target_tool("wait", "Wait for an Android UI resource ID to appear or disappear.",
                 {**_QUERY, "timeoutSeconds": _timeout(120, 15)}, ("resourceId",)),
    _target_tool("assert", "Check whether an Android UI resource ID is present.", _QUERY, ("resourceId",)),
    _target_tool("preview", "Read one PNG preview of the selected Android screen."),
]


def _match(value, pattern, label):
    if not isinstance(value, str) or len(value) > 240 or not re.fullmatch(pattern, value):
        raise Fault("INVALID_ARGUMENTS", f"Invalid Android {label}.", 2)
    return value


def _seconds(args, upper, default):
    value = args.get("timeoutSeconds", default)
    if type(value) is not int or not 1 <= value <= upper:
        raise Fault("INVALID_ARGUMENTS", "Invalid Android timeout.", 2)
    return value


def _apk(project, value):
    if not isinstance(value, str) or not value or "\x00" in value:
        raise Fault("INVALID_ARGUMENTS", "APK must be a project-relative .apk file.", 2)
    path = Path(value)
    if path.is_absolute() or ".." in path.parts or path.suffix != ".apk":
        raise Fault("INVALID_ARGUMENTS", "APK must be a project-relative .apk file.", 2)
    try:
        root = Path(project).resolve(strict=True)
        resolved = (root / path).resolve(strict=True)
        if resolved.is_relative_to(root) and resolved.is_file() and resolved.suffix == ".apk":
            return resolved
    except (OSError, RuntimeError):
        pass
    raise Fault("ANDROID_APK_UNAVAILABLE", "APK is unavailable inside the project.", 2)


def _check_device(serial, *, timeout=10):
    selected = [device for device in devices(timeout=timeout) if device["serial"] == serial]
    if len(selected) != 1:
        raise Fault("ANDROID_DEVICE_UNAVAILABLE", "Select an Android serial shown by android devices.", 3)
    state = selected[0]["state"]
    if state == "unauthorized":
        raise Fault("ANDROID_DEVICE_UNAUTHORIZED", "Authorize Android debugging on the selected device.", 3)
    if state != "device":
        raise Fault("ANDROID_DEVICE_UNAVAILABLE", "The selected Android device is unavailable.", 3)


@contextmanager
def _target(leases, args):
    serial = _match(args.get("serial"), SERIAL, "device serial")
    with leases.target(serial, args.get("leaseId"), args.get("allowDevice", False)):
        _check_device(serial)
        yield serial


def _action(serial, args, project, name):
    if name == "install":
        path = _apk(project, args.get("apk"))
        status, output = adb("install", "-r", str(path), serial=serial, timeout=90)
        success = status == 0 and b"Success" in output.splitlines()
        result = {"installed": True, "apk": args["apk"]}
    elif name == "start":
        component = _match(args.get("component"), _COMPONENT, "activity component")
        if any(type(args.get(key, False)) is not bool for key in ("runtime", "stream")):
            raise Fault("INVALID_ARGUMENTS", "Invalid Android runtime launch option.", 2)
        runtime = args.get("runtime", False) or args.get("stream", False)
        extras = ("--ez", "apploopRuntime", "true") if runtime else ()
        status, output = adb("shell", "am", "start", "-W", "-n", component, *extras,
                             serial=serial, timeout=45)
        success = status == 0 and b"Status: ok" in output.splitlines()
        result = {"started": True, "component": component}
    else:
        package = _match(args.get("package"), PACKAGE, "package name")
        status, _ = adb("shell", "am", "force-stop", package, serial=serial)
        success = status == 0
        result = {"stopped": True, "package": package}
    if not success:
        raise Fault(f"ANDROID_{name.upper()}_FAILED", f"Android app {name} failed on the selected device.", 4)
    return result


def _tap(serial, resource_id):
    nodes = [node for node in hierarchy(serial) if node.get("resourceId") == resource_id]
    if len(nodes) != 1 or not nodes[0]["enabled"] or "bounds" not in nodes[0]:
        raise Fault("ANDROID_TAP_TARGET_UNAVAILABLE",
                    "Android tap requires one visible, enabled node with that resource ID.", 4)
    left, top, right, bottom = nodes[0]["bounds"]
    status, _ = adb("shell", "input", "tap", str((left + right) // 2), str((top + bottom) // 2),
                    serial=serial)
    if status:
        raise Fault("ANDROID_TAP_FAILED", "Android could not deliver the tap.", 4)
    return {"resourceId": resource_id, "tapped": True}


def _condition(serial, resource_id, args, *, wait):
    expected = args.get("present", True)
    if type(expected) is not bool:
        raise Fault("INVALID_ARGUMENTS", "Invalid Android presence condition.", 2)
    deadline = time.monotonic() + (_seconds(args, 120, 15) if wait else 15)
    observed = None
    last_error = None
    while time.monotonic() < deadline:
        try:
            nodes = hierarchy(serial, timeout=min(15, deadline - time.monotonic()))
            observed = any(node.get("resourceId") == resource_id for node in nodes)
            if observed == expected:
                return {"resourceId": resource_id, "present": observed, "passed": True}
        except Fault as error:
            if not wait or error.code not in {"ANDROID_UI_UNAVAILABLE", "ANDROID_COMMAND_TIMEOUT"}:
                raise
            last_error = error
        if not wait:
            break
        time.sleep(max(0, min(0.25, deadline - time.monotonic())))
    if observed is None:
        raise last_error or Fault("ANDROID_UI_UNAVAILABLE", "Android UI evidence is unavailable.", 3)
    raise Fault("ANDROID_ASSERTION_FAILED", "Android UI resource presence did not match the condition.", 1)


def handle(name, args, project, home):
    leases = Leases(home)
    name = name.removeprefix("android_")
    if name == "devices":
        from .android_stream import inventory
        return {"platform": "android", "devices": inventory(home, leases.discover())}
    if name == "avds":
        return {"platform": "android", "avds": avds()}
    if name == "emulator_start":
        return leases.start(_match(args.get("avd"), AVD, "AVD name"), _seconds(args, 600, 180))
    if name == "emulator_stop":
        return leases.stop(args.get("leaseId"))
    with _target(leases, args) as serial:
        if name == "stop":
            from .android_stream import disconnect
            disconnect(home, serial, _match(args.get("package"), PACKAGE, "package name"), args.get("leaseId"))
        if name in ("install", "start", "stop"):
            result = _action(serial, args, project, name)
            if name == "start" and args.get("stream"):
                from .android_stream import connect
                package = args["component"].split("/")[0]
                result["runtimeStream"] = connect(home, serial, package, args.get("leaseId"))
        elif name == "snapshot":
            package = args.get("package")
            if package is not None:
                _match(package, PACKAGE, "package name")
            result = {"nodes": hierarchy(serial, package=package)}
        elif name == "preview":
            result = preview(serial)
        elif name in ("tap", "wait", "assert"):
            resource_id = _match(args.get("resourceId"), RESOURCE_ID, "resource ID")
            if name == "tap":
                from .trace_tools import target_trace
                target = home, serial, resource_id.split(":")[0], args.get("leaseId")
                trace = target_trace(*target, "trace_begin", action="tap", resourceId=resource_id)
                try:
                    result = _tap(serial, resource_id)
                except Fault as error:
                    if "actionId" in trace:
                        target_trace(*target, "trace_finish", actionId=trace["actionId"], ok=False, code=error.code)
                    raise
                if "actionId" in trace:
                    target_trace(*target, "trace_finish", actionId=trace["actionId"], ok=True)
                result.update({k: trace[k] for k in ("actionId", "traceUnavailable") if k in trace})
            else:
                result = _condition(serial, resource_id, args, wait=name == "wait")
        else:
            raise Fault("UNKNOWN_TOOL", "Unknown Android tool.", 2)
        return {"platform": "android", "serial": serial, **result}
