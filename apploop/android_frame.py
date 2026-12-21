"""Local walkthrough evidence from an owned Android emulator's primary display."""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
import re
from time import time_ns
import unicodedata
from xml.etree import ElementTree

from .android_ui import PACKAGE, RESOURCE_ID, _CLASS, _XML_LIMIT, preview
from .android_wire import adb
from .extension_api import Fault


_EMULATOR = re.compile(r"emulator-[0-9]{4}")
_WINDOWS = re.compile(r"^WINDOW MANAGER WINDOWS\b[^\n]*$", re.MULTILINE)
_DISPLAY = re.compile(r"^  Display: mDisplayId=(\d+)\b", re.MULTILINE)
_WINDOW = re.compile(r"^  Window #\d+ Window\{([0-9a-f]+) u(\d+) ([^\n]+)\}:$", re.MULTILINE)
_FOCUS = re.compile(r"^ +mCurrentFocus=Window\{([0-9a-f]+) u(\d+) [^\n]+\}$", re.MULTILINE)
_RECT = r"\[(-?\d{1,5}),\s*(-?\d{1,5})\]\[(-?\d{1,5}),\s*(-?\d{1,5})\]"
_FRAME = re.compile(rf"^    (?:Frames:|mWindowFrames:)[^\n]*?\bframe={_RECT}", re.MULTILINE)
_SESSION = re.compile(r"^    mDisplayId=[0-9]+\b[^\n]*?\bmSession=Session\{[0-9a-f]+ "
                      r"([1-9][0-9]{0,8}):[^}\n]+\}", re.MULTILINE)
_INSET = re.compile(rf"InsetsSource[^\n]*?\b(?:mType|type)=([A-Za-z_]+)[^\n]*?"
                    rf"\b(?:mFrame|frame)={_RECT}")
_INSET_TYPES = frozenset({"statusbars", "navigationbars", "systemgestures", "mandatorysystemgestures",
                          "displaycutout", "itype_status_bar", "itype_navigation_bar",
                          "itype_top_gestures", "itype_bottom_gestures", "itype_left_gestures",
                          "itype_right_gestures", "itype_top_display_cutout", "itype_bottom_display_cutout",
                          "itype_left_display_cutout", "itype_right_display_cutout"})
_STATIC_CLASSES = frozenset({"android.widget.TextView", "android.widget.Button", "android.widget.CheckBox",
                             "android.widget.RadioButton", "android.widget.Switch", "android.widget.ToggleButton",
                             "android.widget.CheckedTextView"})
_APP_WINDOW_TYPES = frozenset({"BASE_APPLICATION", "APPLICATION", "APPLICATION_PANEL", "APPLICATION_ATTACHED_DIALOG",
                               "APPLICATION_SUB_PANEL", "APPLICATION_ABOVE_SUB_PANEL"})
_NODE_LIMIT = 350


@dataclass(frozen=True)
class _Window:
    token: str
    user: str
    package: str
    size: tuple
    rotation: str
    density: int
    bounds: tuple | None
    chrome: tuple
    insets: tuple
    owner_pid: int | None = field(compare=False)


def _unverified():
    return Fault("ANDROID_FRAME_UNVERIFIED", "Android could not verify the selected foreground window.", 4)


def _sensitive():
    return Fault("ANDROID_FRAME_SENSITIVE", "Android detected a secure window or sensitive input.", 4)


def _validate(serial, package, *, optional=False):
    if not isinstance(serial, str) or not _EMULATOR.fullmatch(serial):
        raise Fault("INVALID_ARGUMENTS", "Android walkthrough requires an emulator serial.", 2)
    if optional and package is None:
        return
    if not isinstance(package, str) or len(package) > 240 or not re.fullmatch(PACKAGE, package):
        raise Fault("INVALID_ARGUMENTS", "Invalid Android package name.", 2)


def _chrome(owner, title, kind):
    if owner == "com.android.systemui":
        return ((kind == "STATUS_BAR" and title == "StatusBar")
                or (kind == "NAVIGATION_BAR" and bool(re.fullmatch(r"NavigationBar\d*", title)))
                or (kind == "NAVIGATION_BAR_PANEL" and title in {
                    "ScreenDecorOverlay", "ScreenDecorOverlayBottom", "ScreenDecorHwcOverlay"}))
    return (owner in {"com.android.launcher3", "com.google.android.apps.nexuslauncher"}
            and kind == "NAVIGATION_BAR" and title == "Taskbar")


def _window(serial, package):
    status, raw = adb("shell", "dumpsys", "window", "-a", serial=serial, timeout=5, limit=2 * 1024 * 1024)
    dump = raw.decode("utf-8", errors="replace").replace("\r\n", "\n")
    heading = _WINDOWS.search(dump)
    if status or heading is None:
        raise _unverified()
    windows = dump[heading.end():]
    display_sections = _DISPLAY.split(dump[:heading.start()])
    primary = next((section for number, section in zip(display_sections[1::2], display_sections[2::2])
                    if number == "0"), "")
    size = re.search(r"\bcur=(\d{1,4})x(\d{1,4})\b", primary)
    rotation = re.search(r"^    mRotation=([0-3])\b", primary, re.MULTILINE)
    density = re.search(r"^    init=\d+x\d+ (\d{1,4})dpi\b", primary, re.MULTILINE)
    focus = set(_FOCUS.findall(primary) + _FOCUS.findall(windows))
    if size is None or rotation is None or density is None or len(focus) != 1:
        raise _unverified()
    screen = tuple(map(int, size.groups()))
    dpi = int(density[1])
    if min(screen) <= 0 or max(screen) > 4320 or not 72 <= dpi <= 1280:
        raise _unverified()
    token, user = focus.pop()
    records = _WINDOW.split(windows)
    selected = None
    app_pids = set()
    other = []
    for window_token, owner_user, title, fields in zip(records[1::4], records[2::4], records[3::4], records[4::4]):
        display_id = re.search(r"^    mDisplayId=(\d+)\b", fields, re.MULTILINE)
        if display_id is None:
            raise _unverified()
        if display_id[1] != "0":
            continue
        visible = re.findall(r"^    (?:isVisible|isOnScreen)=(true|false)\b", fields, re.MULTILINE)
        surface = re.search(r"^\s+Surface:.*?\bshown=(true|false)\b", fields, re.MULTILINE)
        if not visible:
            raise _unverified()
        if "true" not in visible and not (surface and surface[1] == "true"):
            continue
        owner = re.search(r"^    mOwnerUid=\d+\b[^\n]*?\bpackage=(\S+)", fields, re.MULTILINE)
        kind = re.search(r"^    mAttrs=\{[^\n]*?\bty=([A-Z_]+)\b", fields, re.MULTILINE)
        if owner is None or kind is None:
            raise _unverified()
        flags = re.search(r"\bfl=([^\n}]+)", fields)
        value = flags[1].split() if flags else []
        if value:
            if ({"SECURE", "FLAG_SECURE"}.intersection(value)
                    or (re.fullmatch(r"0x[0-9a-fA-F]+", value[0]) and int(value[0], 16) & 0x2000)):
                raise _sensitive()
        bounds = _FRAME.search(fields)
        bounds = tuple(map(int, bounds.groups())) if bounds else None
        session = _SESSION.search(fields)
        pid = int(session[1]) if session else None
        if window_token == token and owner_user == user:
            if kind[1] not in _APP_WINDOW_TYPES or not re.fullmatch(PACKAGE, owner[1]):
                raise _unverified()
            if package is not None and owner[1] != package:
                raise _unverified()
            selected = (owner[1], bounds)
            app_pids.add((owner[1], pid))
        else:
            other.append((owner_user, owner[1], title, kind[1], bounds, "NOT_TOUCHABLE" in value))
            if owner_user == user and kind[1] in _APP_WINDOW_TYPES:
                app_pids.add((owner[1], pid))
    if selected is None:
        raise _unverified()
    app, bounds = selected
    chrome = []
    for owner_user, owner, title, kind, rect, untouchable in other:
        if owner_user == user and owner == app and kind in _APP_WINDOW_TYPES:
            continue
        if not _chrome(owner, title, kind):
            raise _unverified()
        if not untouchable:
            chrome.append(rect)
    insets = tuple(dict.fromkeys(tuple(map(int, values)) for kind, *values in _INSET.findall(primary)
                                 if kind.lower() in _INSET_TYPES))
    pids = {pid for owner, pid in app_pids if owner == app}
    owner_pid = next(iter(pids)) if len(pids) == 1 else None
    return _Window(token, user, app, screen, rotation[1], dpi, bounds, tuple(chrome), insets, owner_pid)


def _label(attrs, class_name):
    # UIAutomator cannot identify resource-origin strings. Only expose short
    # read-only widget text and disallow delimiters used by URLs and addresses.
    value = attrs.get("text", "").strip(" ")
    if (class_name in _STATIC_CLASSES and attrs.get("editable") != "true"
            and not attrs.get("input-type") and 0 < len(value) <= 48
            and any(char.isalpha() for char in value)
            and all(unicodedata.category(char)[0] in "LM" or char in " &()-’'!?" for char in value)):
        return value
    return None


def _hierarchy(serial, window):
    status, output = adb("exec-out", "uiautomator", "dump", "/dev/tty", serial=serial,
                         timeout=8, limit=_XML_LIMIT)
    start, end = output.find(b"<hierarchy"), output.rfind(b"</hierarchy>")
    if status or start < 0 or end < start or b"<!" in output[:end]:
        raise _unverified()
    xml = output[start:end + len(b"</hierarchy>")]
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError:
        raise _unverified() from None
    if root.tag != "hierarchy" or len(root) != 1:
        raise _unverified()
    width, height = window.size
    pending = [(root[0], None)]
    nodes = []
    visited = 0
    truncated = False
    while pending:
        element, parent = pending.pop()
        attrs = element.attrib
        visited += 1
        if visited > 4096 or element.tag != "node" or attrs.get("package") != window.package:
            raise _unverified()
        class_name = attrs.get("class", "")
        if (attrs.get("password") == "true" or "Password" in class_name
                or ((attrs.get("editable") == "true" or "EditText" in class_name or attrs.get("input-type"))
                    and attrs.get("text"))):
            raise _sensitive()
        bounds = re.fullmatch(_RECT, attrs.get("bounds", ""))
        if bounds and len(class_name) <= 160 and _CLASS.fullmatch(class_name) and attrs.get("visible-to-user") != "false":
            left, top, right, bottom = map(int, bounds.groups())
            if 0 <= left < right <= width and 0 <= top < bottom <= height:
                if len(nodes) == _NODE_LIMIT:
                    truncated = True
                else:
                    node = {"index": len(nodes), "parent": parent, "class": class_name,
                            "bounds": [left, top, right, bottom],
                            "clickable": attrs.get("clickable") == "true", "enabled": attrs.get("enabled") == "true",
                            "scrollable": attrs.get("scrollable") == "true"}
                    resource = attrs.get("resource-id", "")
                    if len(resource) <= 240 and resource.startswith(window.package + ":") and RESOURCE_ID.fullmatch(resource):
                        node["identifier"] = resource
                    label = _label(attrs, class_name)
                    if label is not None:
                        node["label"] = label
                    nodes.append(node)
                    parent = node["index"]
        pending.extend((child, parent) for child in reversed(element))
    signature = sha256(xml).digest() if root.get("rotation") == window.rotation else None
    return signature, nodes, truncated


def _optional_adb(serial, *args):
    try:
        status, output = adb("shell", *args, serial=serial, timeout=4, limit=128 * 1024)
    except Fault:
        return ""
    return "" if status else output.decode("utf-8", errors="replace")


def _build(serial, window):
    info = {"deviceType": "emulator"}
    release = _optional_adb(serial, "getprop", "ro.build.version.release").strip()
    if re.fullmatch(r"[0-9]{1,3}(?:[.][0-9]{1,3}){0,2}", release):
        info["runtime"] = f"Android {release}"
    package = re.escape(window.package)
    details = _optional_adb(serial, "dumpsys", "package", window.package)
    block = re.search(rf"^  Package \[{package}\] \([0-9a-f]+\):\s*\n((?:^    [^\n]*\n)+)",
                      details, re.MULTILINE)
    if block:
        code = re.search(r"^    versionCode=(\d{1,18})\b", block[1], re.MULTILINE)
        name = re.search(r"^    versionName=([0-9][A-Za-z0-9._+-]{0,63})$", block[1], re.MULTILINE)
        if code:
            info["versionCode"] = int(code[1])
        if name:
            info["versionName"] = name[1]
    paths = _optional_adb(serial, "pm", "path", "--user", window.user, window.package)
    allowed = re.compile(rf"package:(/data/app/(?:~~[A-Za-z0-9_=-]{{1,96}}/)?"
                         rf"{package}-[A-Za-z0-9_=-]{{1,96}}/base[.]apk)")
    base = [match[1] for line in paths.splitlines() if (match := allowed.fullmatch(line))]
    if len(base) == 1 and len(paths.splitlines()) == 1:
        digest = _optional_adb(serial, "sha256sum", base[0]).strip()
        match = re.fullmatch(rf"([0-9a-f]{{64}})[ \t]+{re.escape(base[0])}", digest)
        if match:
            info["appDigest"] = match[1]
    return info


def _check_window(serial, previous):
    current = _window(serial, previous.package)
    if current != previous:
        raise _unverified()
    return current


def freeze(serial, package=None, *, include_owner_pid=False):
    """Read one PNG with bounded, independently sampled UI and window evidence."""
    _validate(serial, package, optional=True)
    window = _window(serial, package)
    build = _build(serial, window)
    before, nodes, truncated = _hierarchy(serial, window)
    first_pid = _check_window(serial, window).owner_pid
    image = preview(serial)
    captured_at = time_ns() // 1_000_000
    image_pid = _check_window(serial, window).owner_pid
    after, _, _ = _hierarchy(serial, window)
    last_pid = _check_window(serial, window).owner_pid
    if (image["width"], image["height"]) != window.size:
        raise _unverified()
    verified = bool(before and before == after and nodes)
    frame = {"platform": "android", "package": window.package, **image, "unit": "px",
            "nodes": nodes if verified else [], "truncated": truncated if verified else False,
            "consistency": "verifiedWindow" if verified else "imageOnly", "capturedAt": captured_at, "build": build}
    if include_owner_pid and window.owner_pid == first_pid == image_pid == last_pid:
        frame["ownerPid"] = window.owner_pid
    return frame


def _point(args, x_key, y_key, size):
    values = (args.get(x_key), args.get(y_key))
    if any(type(value) not in (int, float) or not 0 <= value <= 1 for value in values):
        raise Fault("INVALID_ARGUMENTS", "Android gesture coordinates must be normalized numbers.", 2)
    return tuple(round(value * (limit - 1)) for value, limit in zip(values, size))


def _touch_bounds(window):
    if window.bounds is None or not window.insets or any(rect is None for rect in window.chrome):
        raise _unverified()
    width, height = window.size
    left, top, right, bottom = window.bounds
    if not (0 <= left < right <= width and 0 <= top < bottom <= height):
        raise _unverified()
    # Android can reveal hidden system controls from the display edges.
    edge = (24 * window.density + 159) // 160
    left, top = max(left, edge), max(top, edge)
    right, bottom = min(right, width - edge), min(bottom, height - edge)
    for x1, y1, x2, y2 in (*window.chrome, *window.insets):
        # Offscreen or empty inset sources represent a disabled region.
        if x1 >= x2 or y1 >= y2 or x1 >= width or y1 >= height or x2 <= 0 or y2 <= 0:
            continue
        # Choose the corresponding edge strips by the source's shape and location.
        if x2 - x1 >= y2 - y1:
            if y1 <= 0:
                top = max(top, y2)
            elif y2 >= height:
                bottom = min(bottom, y1)
            else:
                raise _unverified()
        elif x1 <= 0:
            left = max(left, x2)
        elif x2 >= width:
            right = min(right, x1)
        else:
            raise _unverified()
    return left, top, right, bottom


def gesture(serial, package, args):
    """Deliver at most one tap or straight swipe to the selected app's safe interior."""
    _validate(serial, package)
    operation = args.get("operation")
    if operation not in ("tapPoint", "swipe"):
        raise Fault("INVALID_ARGUMENTS", "Unsupported Android walkthrough gesture.", 2)
    window = _window(serial, package)
    start = _point(args, "x", "y", window.size)
    points = [start]
    if operation == "swipe":
        points.append(_point(args, "endX", "endY", window.size))
    left, top, right, bottom = _touch_bounds(window)
    if any(not (left <= x < right and top <= y < bottom) for x, y in points):
        raise Fault("ANDROID_GESTURE_OUTSIDE_APP", "Android gesture must remain within the app's touchable area.", 4)
    # Both endpoints are inside one rectangle, so a straight swipe stays within it.
    verb = "tap" if operation == "tapPoint" else "swipe"
    coordinates = [str(value) for point in points for value in point]
    duration = ["300"] if operation == "swipe" else []
    status, _ = adb("shell", "input", "-d", "0", verb, *coordinates, *duration,
                    serial=serial, timeout=5, limit=4096)
    if status:
        raise Fault("ANDROID_GESTURE_FAILED", "Android could not deliver the gesture.", 4)
    return {"activated": True, "platform": "android", "package": window.package, "operation": operation}
