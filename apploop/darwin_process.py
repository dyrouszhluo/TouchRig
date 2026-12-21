"""Check for a Darwin process exit without taking ownership of the child."""

from contextlib import closing
import errno
import select
import sys


def has_exited(pid):
    """Require a kernel exit notification or an unambiguous missing process.

    An unreaped exit can still pass kill(pid, 0). Registering NOTE_EXIT after
    that exit returns ESRCH on Darwin. A stopped process is still a valid
    event target. Never wait on the simulator or interfere with LLDB.
    """
    if sys.platform != "darwin":
        return False
    try:
        note = select.kevent(pid, filter=select.KQ_FILTER_PROC,
                             flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT, fflags=select.KQ_NOTE_EXIT)
        with closing(select.kqueue()) as queue:
            events = queue.control([note], 1, 0)
    except (AttributeError, OSError, OverflowError, ValueError):
        # An unavailable probe is inconclusive. Preserve the signal check.
        return False
    for event in events:
        if event.ident != pid or event.filter != select.KQ_FILTER_PROC:
            continue
        if event.flags & select.KQ_EV_ERROR:
            return event.data == errno.ESRCH
        return bool(event.fflags & select.KQ_NOTE_EXIT)
    return False
