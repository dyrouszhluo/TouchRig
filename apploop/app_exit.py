"""Detect the loss of a launched simulator process and correlate local Apple crash reports.

Diagnostics are best effort. Never put report text, paths, registers, PIDs or
simulator IDs into the public result. Symbolicate only the current build.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import plistlib
import re
import stat
import subprocess
import time
import uuid

from .darwin_process import has_exited
from .reports import redact

# CrashReporter writes asynchronously, sometimes several seconds after process loss.
_REPORT_WAIT = 20.0
_TOOL_WAIT = 3.0
_MAX_REPORT = 16 * 1024 * 1024
_SIGNALS = {"SIGABRT", "SIGBUS", "SIGFPE", "SIGILL", "SIGSEGV", "SIGTRAP", "SIGSYS"}
_ARCHES = {"arm64", "arm64e", "x86_64", "x86_64h"}
_SOURCE = re.compile(r"\((?:[^()\n]*/)?([\w .+-]{1,120}\.(?:swift|m|mm|c|cc|cpp|cxx|h|hpp)):(\d{1,8})(?::\d+)?\)$")


class ProcessGone(Exception):
    def __init__(self, step=0):
        super().__init__("The launched simulator process exited.")
        self.step = step
        self.ended = time.time()


def alive(pid):
    if type(pid) is not int or pid <= 1:
        raise ValueError("Invalid simulator app PID.")
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    # kill(pid, 0) can succeed after exit, until the parent collects the child.
    return not has_exited(pid)


def _instant(stamp):
    for fmt in ("%Y-%m-%d %H:%M:%S.%f %z", "%Y-%m-%d %H:%M:%S %z"):
        try:
            return datetime.strptime(stamp, fmt).timestamp()
        except ValueError:
            continue
    raise ValueError("Unknown diagnostic timestamp")


def _load(path, earliest):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mtime < earliest or not 0 < info.st_size <= _MAX_REPORT):
            return None
        raw = stream.read(_MAX_REPORT + 1)
    if len(raw) != info.st_size:
        return None
    head, body = raw.split(b"\n", 1)
    if json.loads(head).get("bug_type") != "309":
        return None
    return json.loads(body)


def _tool(deadline, *args):
    left = deadline - time.monotonic()
    if left <= 0:
        return []
    try:
        proc = subprocess.run(["xcrun", *args], timeout=left, check=False, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return []
    return proc.stdout.splitlines() if proc.returncode == 0 else []


def _frame_offsets(frames, image_index, image):
    """Keep the fault PC. Caller frames hold return PCs, often past the source line."""
    # ARM64 instructions are four bytes. On variable-width x86, the byte
    # immediately before the return address is still inside the call.
    back = 4 if image["arch"] in ("arm64", "arm64e") else 1
    result = []
    for position, frame in enumerate(frames[:128]):
        if frame.get("imageIndex") != image_index:
            continue
        offset = frame.get("imageOffset")
        adjust = back if position else 0
        # Validate the raw offset first. Never pull a foreign address in range.
        if type(offset) is int and adjust <= offset < image["size"]:
            result.append(offset - adjust)
            if len(result) == 24:
                break
    return result


def _symbolicate(app, image, offsets, deadline):
    """Use the matching slice of the dSYM, even for a universal simulator build."""
    arch, name = image["arch"], image["name"]
    expected = uuid.UUID(image["uuid"])
    symbols = app.with_suffix(".app.dSYM") / "Contents" / "Resources" / "DWARF" / name
    if not symbols.is_file() or symbols.resolve() != symbols:
        return "no_symbols", []
    listing = _tool(deadline, "dwarfdump", "--uuid", symbols)
    if not listing:
        return "unavailable", []
    if not any(row.lower().startswith(f"uuid: {expected} ({arch})") for row in listing):
        return "uuid_mismatch", []
    base = image["base"]
    addresses = [hex(base + n) for n in offsets if type(n) is int and 0 <= n < image["size"]]
    if not addresses:
        return "no_frames", []
    output = _tool(deadline, "atos", "-arch", arch, "-o", symbols, "-l", hex(base), *addresses)
    frames = []
    for line in output:
        match = _SOURCE.search(line)
        if match and int(match[2]) > 0:
            name = redact(match[1])
            if name == match[1]:
                frames.append({"file": name, "line": int(match[2])})
    return ("matched", frames[:6]) if frames else ("no_lines", [])


@dataclass(frozen=True)
class Launch:
    app: Path
    bundle: str
    udid: str
    started: float
    pid: int

    def guard(self, cancelled, step=lambda: 0):
        """Preserve explicit cancellation, but interrupt UI/network waits on exit."""
        def poll():
            if cancelled and cancelled():
                return True
            if not alive(self.pid):
                raise ProcessGone(step())
            return False
        return poll

    def _matches(self, report, executable, ended):
        if not report or report.get("procName") != executable or report.get("pid") != self.pid:
            return False
        path = Path(report["procPath"])
        # CrashReporter sometimes omits the entire bundleInfo block on a
        # startup crash. Never excuse a conflicting or malformed identifier.
        if "bundleInfo" in report and report["bundleInfo"]["CFBundleIdentifier"] != self.bundle:
            return False
        return (path.name == executable and path.parent.name == self.app.name
                and self.udid.lower() == path.parts[path.parts.index("Devices") + 1].lower()
                and self.started - 1 <= _instant(report["procLaunch"]) <= _instant(report["captureTime"]) <= ended + 1
                and report["exception"]["signal"] in _SIGNALS)

    def _record(self, report, executable):
        exc = report["exception"]
        crash = {"signal": exc["signal"], "frames": [], "symbolication": "no_app_frame"}
        if re.fullmatch(r"EXC_[A-Z_]{1,32}", exc.get("type", "")):
            crash["exception"] = exc["type"]
        try:
            frames = report["threads"][report["faultingThread"]]["frames"]
            images = report["usedImages"]
            for frame in frames[:128]:
                idx = frame["imageIndex"]
                image = images[idx]
                if (image.get("name") not in (executable, executable + ".debug.dylib")
                        or image.get("arch") not in _ARCHES
                        or Path(image["path"]) != Path(report["procPath"]).with_name(image["name"])):
                    continue
                offsets = _frame_offsets(frames, idx, image)
                crash["architecture"] = image["arch"]
                crash["symbolication"], crash["frames"] = _symbolicate(
                    self.app, image, offsets, time.monotonic() + _TOOL_WAIT)
                break
        except (OSError, KeyError, IndexError, ValueError, TypeError, AttributeError, RuntimeError):
            crash["symbolication"] = "unavailable"
        return crash

    def _find(self, directory, executable, ended, cancelled, timeout):
        deadline = time.monotonic() + timeout
        prefix = executable + "-"
        seen = set()
        while True:
            if cancelled and cancelled():
                raise InterruptedError("Cancelled while waiting for diagnostics.")
            for path in directory.iterdir():
                if not path.name.startswith(prefix) or path.suffix != ".ips":
                    continue
                try:
                    info = path.lstat()
                    stamp = (info.st_ino, info.st_size, info.st_mtime_ns)
                    if (info.st_mtime < self.started - 1 or stamp in seen or
                            not stat.S_ISREG(info.st_mode)):
                        continue
                    seen.add(stamp)
                    report = _load(path, self.started - 1)
                    if not self._matches(report, executable, ended):
                        continue
                    crash = self._record(report, executable)
                    # Without bundle metadata, require a concrete app frame
                    # from this build's dSYM (path, image UUID and CPU slice).
                    if "bundleInfo" in report or crash["symbolication"] == "matched":
                        return crash
                except (OSError, ValueError, TypeError, IndexError, KeyError, AttributeError, OverflowError, RecursionError):
                    continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(0.15, remaining))

    def diagnose(self, cancelled=None, *, directory=None, timeout=_REPORT_WAIT, ended=None):
        """Call only after observing process loss, before deleting the Debug product."""
        fallback = {"code": "APP_EXITED", "message": "The simulator app exited. No matching crash was confirmed."}
        directory = directory or Path.home() / "Library/Logs/DiagnosticReports"
        try:
            info = self.app / "Info.plist"
            if (directory.is_symlink() or info.is_symlink() or not info.is_file()
                    or info.stat().st_size > 1024 * 1024):
                return fallback
            settings = plistlib.loads(info.read_bytes())
            executable = settings["CFBundleExecutable"]
            if (settings["CFBundleIdentifier"] != self.bundle or not isinstance(executable, str)
                    or not executable or executable in (".", "..") or "/" in executable):
                return fallback
            now = time.time()
            if ended is None:
                ended = now
            remaining = max(0.0, timeout - max(0.0, now - ended))
            crash = self._find(directory, executable, ended, cancelled, remaining)
        except InterruptedError:
            raise
        except (OSError, ValueError, TypeError, KeyError, AttributeError, plistlib.InvalidFileException, RecursionError):
            return fallback
        if not crash:
            return fallback
        message = "Simulator app crashed with " + crash["signal"]
        if crash["frames"]:
            top = crash["frames"][0]
            message += f" at {top['file']}:{top['line']}"
        return {"code": "APP_CRASHED", "message": message + ".", "crash": crash}
