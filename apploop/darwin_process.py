"""Read Darwin process information without spawning a command."""

import ctypes
from functools import lru_cache
import sys


class _BsdInfo(ctypes.Structure):
    # Darwin's proc_bsdinfo from the SDK sys/proc_info.h.
    _fields_ = [
        ("flags", ctypes.c_uint32), ("status", ctypes.c_uint32), ("xstatus", ctypes.c_uint32),
        ("pid", ctypes.c_uint32), ("ppid", ctypes.c_uint32), ("uid", ctypes.c_uint32),
        ("gid", ctypes.c_uint32), ("ruid", ctypes.c_uint32), ("rgid", ctypes.c_uint32),
        ("svuid", ctypes.c_uint32), ("svgid", ctypes.c_uint32), ("reserved", ctypes.c_uint32),
        ("comm", ctypes.c_char * 16), ("name", ctypes.c_char * 32),
        ("nfiles", ctypes.c_uint32), ("pgid", ctypes.c_uint32), ("pjobc", ctypes.c_uint32),
        ("terminal", ctypes.c_uint32), ("terminal_pgid", ctypes.c_uint32), ("nice", ctypes.c_int32),
        ("start_seconds", ctypes.c_uint64), ("start_micros", ctypes.c_uint64),
    ]


@lru_cache(maxsize=1)
def _proc_pidinfo():
    if sys.platform != "darwin":
        return None
    try:
        probe = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidinfo
        probe.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        return probe
    except (OSError, AttributeError):
        return None


def is_zombie(pid):
    probe = _proc_pidinfo()
    if probe is None or pid >= 2**31:
        return False
    info = _BsdInfo()
    size = ctypes.sizeof(info)
    # PROC_PIDTBSDINFO with arg=1 includes zombies. Darwin reports SZOMB as 5.
    try:
        return probe(pid, 3, 1, ctypes.byref(info), size) == size and info.pid == pid and info.status == 5
    except OSError:
        return False
