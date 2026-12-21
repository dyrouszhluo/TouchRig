"""Signal only subprocesses launched in a session owned by AppLoop."""
import os


def signal_group(process, sig, *, descendants=False):
    """Fall back to the owned child if a group exits or cannot be signalled."""
    if not descendants and process.poll() is not None:
        return
    try:
        os.killpg(process.pid, sig)
    except (ProcessLookupError, PermissionError):
        # A group can disappear between poll and killpg. Do not turn a
        # completed command into an error or send another group signal.
        if process.poll() is None:
            try:
                process.send_signal(sig)
            except ProcessLookupError:
                pass
