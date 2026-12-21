"""Decode the Android logger wire format and project it into failure evidence."""

from dataclasses import dataclass, field
import re
import struct
from typing import Optional


SECOND = 1_000_000_000
_HEADER = struct.Struct("<HHiIIIII")
_EVENT_ID = struct.Struct("<I")
_INT = struct.Struct("<i")
_MAX_RECORD = 5 * 1024
_PROCESS = rb"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+(?::[A-Za-z0-9_.$]+)?"
_JAVA_OWNER = re.compile(rb"Process: (" + _PROCESS + rb"), PID: ([1-9][0-9]{0,9})")
_NATIVE_OWNER = re.compile(rb"pid: ([1-9][0-9]{0,9}), tid: [0-9]+, name: [^\r\n]*? +>>> (" + _PROCESS + rb") <<<")
_LIBC_SIGNAL = re.compile(rb"Fatal signal ([0-9]{1,2}) \((SIG[A-Z0-9]+)\), [^\r\n]*? in tid [0-9]+ .*?, pid ([0-9]{1,10}) \(([^\r\n]*)\)")
_DEBUG_SIGNAL = re.compile(rb"signal ([0-9]{1,2}) \((SIG[A-Z0-9]+)\), ")
_JAVA_FRAME = re.compile(rb"[ \t]+at [A-Za-z0-9_$./<>]+\([^\r\n()]*\)")
_NATIVE_FRAME = re.compile(rb"[ \t]+#[0-9]{2,3} +pc +[0-9a-fA-F]+ ")
_EXCEPTION = re.compile(rb"(?:Caused by: )?([A-Za-z_$][A-Za-z0-9_.$]*)(?::.*)?")
_EXCEPTIONS = frozenset({
    b"android.os.DeadObjectException",
    b"android.os.NetworkOnMainThreadException", b"java.io.IOException",
    b"java.lang.ArithmeticException", b"java.lang.AssertionError",
    b"java.lang.ClassCastException", b"java.lang.ClassNotFoundException",
    b"java.lang.IllegalArgumentException", b"java.lang.IllegalStateException",
    b"java.lang.IndexOutOfBoundsException", b"java.lang.ArrayIndexOutOfBoundsException",
    b"java.lang.LinkageError", b"java.lang.NoClassDefFoundError",
    b"java.lang.NullPointerException", b"java.lang.NumberFormatException",
    b"java.lang.OutOfMemoryError", b"java.lang.RuntimeException",
    b"java.lang.SecurityException", b"java.lang.StackOverflowError",
    b"java.lang.UnsatisfiedLinkError", b"java.lang.UnsupportedOperationException",
    b"java.util.ConcurrentModificationException", b"kotlin.KotlinNullPointerException",
    b"kotlin.NotImplementedError", b"kotlin.UninitializedPropertyAccessException",
    b"kotlinx.coroutines.TimeoutCancellationException",
})
_SIGNALS = {4: b"SIGILL", 5: b"SIGTRAP", 6: b"SIGABRT", 7: b"SIGBUS", 8: b"SIGFPE",
            11: b"SIGSEGV", 16: b"SIGSTKFLT", 24: b"SIGXCPU", 25: b"SIGXFSZ", 31: b"SIGSYS"}
_ANR_REASONS = {
    b"input dispatching timed out": "inputDispatch",
    b"executing service ": "service",
    b"broadcast of intent ": "broadcast",
    b"contentprovider not responding": "contentProvider",
    b"no response to onstartjob": "jobService",
    b"no response to onstopjob": "jobService",
}


@dataclass
class Record:
    time: int
    uid: int
    pid: int
    tid: int
    payload: bytes = field(repr=False)


@dataclass
class Evidence:
    time: int
    pid: int
    process: Optional[bytes] = field(repr=False)
    kind: str
    sources: set[str]
    exception: Optional[str] = None
    signal: Optional[str] = None
    frames: Optional[int] = None
    anr_reason: Optional[str] = None
    recoverable: Optional[bool] = None


def read_records(data, buffer_id, permitted_uids):
    """Reject the entire dump if framing is unusable. Never recover on a guessed offset."""
    records = []
    offset = 0
    while offset < len(data):
        size, header, pid, tid, sec, nsec, log_id, uid = _HEADER.unpack_from(data, offset)
        end = offset + header + size
        if header != _HEADER.size or not 0 < size <= _MAX_RECORD - header or end > len(data):
            raise ValueError
        if nsec >= SECOND or log_id != buffer_id:
            raise ValueError
        # UID and PID are fields supplied by logd, independent of message contents.
        if uid in permitted_uids and pid > 0:
            records.append(Record(sec * SECOND + nsec, uid, pid, tid, data[offset + header:end]))
        offset = end
    return records


def _event_fields(payload):
    tag = _EVENT_ID.unpack_from(payload)[0]
    if tag not in {30008, 30011, 30014, 30039} or payload[4:5] != b"\x03" or len(payload) < 6:
        return None, []
    count = payload[5]
    if not 3 <= count <= 9:
        return None, []
    offset = 6
    fields = []
    for _ in range(count):
        kind = payload[offset:offset + 1]
        if kind not in (b"\x00", b"\x02"):
            return None, []
        number = _INT.unpack_from(payload, offset + 1)[0]
        offset += 5
        if kind == b"\x02":
            if not 0 <= number <= len(payload) - offset:
                return None, []
            fields.append(payload[offset:offset + number])
            offset += number
        else:
            fields.append(number)
    return tag, fields


def owns_process(name, package):
    return isinstance(name, bytes) and (name == package or (
        name.startswith(package + b":") and re.fullmatch(_PROCESS, name) is not None
    ))


def _exception(name):
    return name.decode("ascii") if name in _EXCEPTIONS else None


def _signal(number, name):
    return name.decode("ascii") if _SIGNALS.get(int(number)) == name else None


def _events(records, package, uid):
    evidence, lifetimes = [], {}
    for record in records:
        try:
            tag, fields = _event_fields(record.payload)
        except struct.error:
            continue
        if not tag or record.uid != 1000:
            continue
        user, pid, name = fields[:3]
        if type(pid) is not int or pid <= 0:
            continue
        if tag == 30014 and len(fields) >= 4 and type(name) is int and isinstance(fields[3], bytes):
            process = fields[3]
            owner = process if name == uid and owns_process(process, package) else None
            lifetimes.setdefault(pid, []).append((record.time, "start", owner))
        elif tag == 30011:
            owner = name if user == uid // 100000 and owns_process(name, package) else None
            lifetimes.setdefault(pid, []).append((record.time, "death", owner))
        elif user == uid // 100000 and owns_process(name, package):
            if len(fields) >= 5 and isinstance(fields[4], bytes):
                detail = fields[4]
                if tag == 30008:
                    reason = next((value for prefix, value in _ANR_REASONS.items()
                                   if detail.lower().startswith(prefix)), None)
                    evidence.append(Evidence(record.time, pid, name, "anr", {"am_anr"}, anr_reason=reason))
                elif detail == b"Native crash":
                    recoverable = fields[8] == 1 if len(fields) == 9 and fields[8] in (0, 1) else None
                    evidence.append(Evidence(record.time, pid, name, "nativeCrash", {"am_crash"},
                                             recoverable=recoverable))
                else:
                    evidence.append(Evidence(record.time, pid, name, "javaCrash", {"am_crash"},
                                             exception=_exception(detail)))
    for changes in lifetimes.values():
        changes.sort(key=lambda change: change[0])
    return evidence, lifetimes


def _text(record):
    priority = record.payload[0]
    tag, delimiter, body = record.payload[1:].partition(b"\0")
    if not delimiter or priority not in (6, 7):
        return b"", []
    return tag, body.split(b"\0", 1)[0].split(b"\n")


def _java(record, lines, package):
    if len(lines) < 2 or not lines[0].startswith(b"FATAL EXCEPTION: "):
        return None
    owner = _JAVA_OWNER.fullmatch(lines[1])
    if not owner or int(owner[2]) != record.pid or not owns_process(owner[1], package):
        return None
    # RuntimeInit logs the metadata and the throwable in one write on AOSP. Arbitrary
    # class and frame names are used only to recognize shape, and are never returned.
    primary = _EXCEPTION.fullmatch(lines[2]) if len(lines) > 2 else None
    frames = sum(bool(_JAVA_FRAME.fullmatch(line)) for line in lines[2:]) or None
    return Evidence(record.time, record.pid, owner[1], "javaCrash", {"AndroidRuntime"},
                    exception=_exception(primary[1]) if primary else None, frames=frames)


def _native_dump(time, lines, package, uid):
    owner = next((match for line in lines if (match := _NATIVE_OWNER.fullmatch(line))), None)
    if owner is None or not owns_process(owner[2], package) or int(owner[1]) >= 2**31:
        return None
    uids = {line.removeprefix(b"uid: ") for line in lines if line.startswith(b"uid: ")}
    if uids != {str(uid).encode()}:
        return None
    signal = next((_signal(*match.groups()) for line in lines if (match := _DEBUG_SIGNAL.match(line))), None)
    frames = sum(bool(_NATIVE_FRAME.match(line)) for line in lines) or None
    return Evidence(time, int(owner[1]), owner[2], "nativeCrash", {"DEBUG"}, signal=signal, frames=frames)


def _crashes(records, package, uid):
    evidence, dumps = [], {}
    for record in sorted(records, key=lambda entry: entry.time):
        tag, lines = _text(record)
        if tag == b"AndroidRuntime" and record.uid == uid:
            crash = _java(record, lines, package)
            if crash is not None:
                evidence.append(crash)
        elif tag == b"libc" and record.uid == uid and lines:
            match = _LIBC_SIGNAL.fullmatch(lines[0])
            if match and int(match[3]) == record.pid:
                name = match[4] if owns_process(match[4], package) else None
                evidence.append(Evidence(record.time, record.pid, name, "nativeCrash", {"libc"},
                                         signal=_signal(match[1], match[2])))
        elif tag == b"DEBUG" and record.uid in {0, 1000, uid}:
            # A tombstone is a sequence emitted by one crash_dump process and thread.
            key = record.uid, record.pid, record.tid
            for line in lines:
                if line.startswith(b"*** *** *** ***"):
                    previous = dumps.pop(key, None)
                    if previous is not None:
                        crash = _native_dump(*previous, package, uid)
                        if crash is not None:
                            evidence.append(crash)
                    dumps[key] = (record.time, [])
                if key in dumps:
                    start, rows = dumps[key]
                    if len(rows) < 256 and record.time - start < 10 * SECOND:
                        rows.append(line)
    for dump in dumps.values():
        crash = _native_dump(*dump, package, uid)
        if crash is not None:
            evidence.append(crash)
    return evidence


def _turnover(changes, earlier, later):
    return any(earlier <= time <= later for time, _, _ in changes)


def _combine(evidence, lifetimes):
    combined, latest = [], {}
    for event in sorted(evidence, key=lambda entry: entry.time):
        key = event.kind, event.pid
        previous = latest.get(key)
        changes = lifetimes.get(event.pid, ())
        if (previous is None or event.time - previous.time > 5 * SECOND
                or _turnover(changes, previous.time, event.time)
                or event.process and previous.process and event.process != previous.process
                or previous.sources & event.sources):
            latest[key] = event
            combined.append(event)
            continue
        previous.sources.update(event.sources)
        previous.process = previous.process or event.process
        previous.exception = previous.exception or event.exception
        previous.signal = previous.signal or event.signal
        previous.frames = previous.frames or event.frames
        if previous.recoverable is None:
            previous.recoverable = event.recoverable
    return combined


def _confirmed(event, direct, changes):
    # Activity Manager names the process in am_crash and am_anr. Another package
    # can declare that global process name, so require independent UID evidence.
    earlier = next((change for change in reversed(changes) if change[0] <= event.time), None)
    if earlier is not None:
        _, action, owner = earlier
        if action == "start":
            return owner == event.process
    return any(
        abs(row.time - event.time) <= 5 * SECOND
        and (row.process is None or row.process == event.process)
        and not _turnover(changes, min(row.time, event.time), max(row.time, event.time))
        for row in direct
    )


def collect(events, crash, package, uid):
    reported, lifetimes = _events(events, package, uid)
    evidence = _crashes(crash, package, uid)
    direct = {}
    for row in evidence:
        direct.setdefault(row.pid, []).append(row)
    evidence.extend(row for row in reported
                    if _confirmed(row, direct.get(row.pid, ()), lifetimes.get(row.pid, ())))
    return _combine(evidence, lifetimes), lifetimes


def exited(event, changes):
    """Only a matching Activity Manager death record can confirm exit."""
    for when, action, name in changes:
        if when < event.time:
            continue
        if action == "death":
            return event.process is not None and name == event.process
        break
    return False
