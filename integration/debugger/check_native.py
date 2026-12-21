"""Exercise the Xcode adapter with a temporary C child owned by this script."""

import os
from pathlib import Path
import queue
import select
import signal
import subprocess
import tempfile
import time

from apploop.debugger import Debugger
from apploop.session_protocol import SessionError


SOURCE = r"""
#include <errno.h>
#include <signal.h>
#include <unistd.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>

__attribute__((noinline))
static int multiply(int input) {
    int product = input * 2;
    return product;
}

__attribute__((noinline))
static int measure(void) {
    int learned = 21;
    bool complete = true;
    int accessToken = 987654321;
    const char *message = "debug-fixture-private-text";
    const void *address = message;
    int result = multiply(learned); // SOURCE_BREAKPOINT
    return result + complete + (accessToken && address);
}

int main(void) {
    setvbuf(stdout, NULL, _IONBF, 0);
    puts("ready");
    char input;
    for (;;) {
        ssize_t bytes = read(STDIN_FILENO, &input, 1);
        if (bytes == -1 && errno == EINTR)
            continue;
        if (bytes != 1)
            return 0;
        if (input == 'm')
            printf("%d\n", measure());
        if (input == 's')
            raise(SIGSTOP);
        if (input == 'x')
            abort();
        if (input == 'q')
            return 0;
    }
    return 0;
}
"""


def line(child):
    assert select.select([child.stdout], [], [], 5)[0], "Fixture produced no output"
    return child.stdout.readline().strip()


def send(child, command):
    child.stdin.write(command)
    child.stdin.flush()


def event(events, state, previous=None, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            status = events.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty:
            break
        if status["state"] == state and (previous is None or status["stopId"] != previous):
            return status
        if status["state"] == "error":
            raise AssertionError(status)
    raise AssertionError(f"No {state} event")


def check_stale(debugger, stop):
    try:
        debugger.invoke("threads", {"stopId": stop})
    except SessionError as error:
        assert error.code == "DEBUGGER_STALE_STOP", error.public()
    else:
        raise AssertionError("A resumed stop still allowed inspection")


def exercise(debugger, child, events, source_line):
    attached = debugger.invoke("attach", {"breakpoints": [
        {"path": "fixture.c", "line": source_line}, {"symbol": "multiply"},
    ]})
    assert attached["state"] == "running", attached
    assert all(item["verified"] for item in attached["breakpoints"]), attached
    send(child, b"m")
    first = event(events, "stopped")
    assert first["reason"] == "breakpoint", first
    stop = first["stopId"]
    threads = debugger.invoke("threads", {"stopId": stop})["threads"]
    assert threads and first["threadId"] in {item["id"] for item in threads}, threads
    frames = debugger.invoke("stack", {"stopId": stop})["frames"]
    assert (frames[0]["path"], frames[0]["line"]) == ("fixture.c", source_line), frames
    scopes = debugger.invoke("scopes", {"stopId": stop, "frameId": frames[0]["id"]})["scopes"]
    assert scopes, scopes
    locals_ = debugger.invoke("variables", {"stopId": stop, "variablesReference": scopes[0]["variablesReference"]})
    values = {item["name"]: item["value"] for item in locals_["variables"]}
    assert values["learned"] == 21 and values["complete"] is True, values
    assert values["accessToken"] == values["message"] == values["address"] == "<redacted>", values
    assert "thread" in debugger.local_command("thread info")["output"]
    assert "42" in debugger.local_expression("learned * 2", stop)["output"]
    debugger.invoke("stepIn", {"stopId": stop})
    check_stale(debugger, stop)
    second = event(events, "stopped", stop)
    assert second["reason"] in {"step", "breakpoint", "function breakpoint"}, second
    second_frames = debugger.invoke("stack", {"stopId": second["stopId"]})["frames"]
    assert second_frames[0]["name"].startswith("multiply"), second_frames
    debugger.invoke("next", {"stopId": second["stopId"]})
    third = event(events, "stopped", second["stopId"])
    debugger.invoke("stepOut", {"stopId": third["stopId"]})
    fourth = event(events, "stopped", third["stopId"])
    debugger.invoke("continue", {"stopId": fourth["stopId"]})
    assert line(child) == b"44"
    paused = debugger.invoke("pause", {})
    assert paused["state"] == "stopped" and paused["reason"] == "pause", paused
    assert event(events, "stopped")["stopId"] == paused["stopId"]
    assert debugger.invoke("detach", {})["state"] == "detached"
    send(child, b"m")
    assert line(child) == b"44", "Detach failed to resume the fixture"

    send(child, b"s")
    startup_deadline = time.monotonic() + 5
    wait_pid = 0
    while wait_pid == 0 and time.monotonic() < startup_deadline:
        time.sleep(0.02)
        wait_pid, wait_status = os.waitpid(child.pid, os.WUNTRACED | os.WNOHANG)
    assert wait_pid == child.pid and os.WIFSTOPPED(wait_status), "The fixture failed to stop before attach"
    startup = debugger.invoke("attach", {"waitForDebugger": True})
    assert startup["state"] == "running", startup
    send(child, b"m")
    assert line(child) == b"44", "Attach failed to continue the fixture from a startup stop"
    debugger.invoke("detach", {})

    stopped = debugger.invoke("attach", {"stopOnEntry": True})
    assert stopped["state"] == "stopped" and stopped["reason"] == "entry", stopped
    assert event(events, "stopped")["stopId"] == stopped["stopId"]
    debugger.invoke("continue", {"stopId": stopped["stopId"]})
    send(child, b"x")
    crashed = event(events, "stopped", stopped["stopId"])
    assert crashed["reason"] == "exception", crashed
    assert crashed.get("signal") == "SIGABRT" or crashed.get("exception") == "EXC_CRASH", crashed
    debugger._check_identity()
    debugger.invoke("continue", {"stopId": crashed["stopId"]})
    # Platforms may report another Exception stop if LLDB suppresses delivery on first continue.
    deadline = time.monotonic() + 8
    while debugger.status()["state"] != "exited" and time.monotonic() < deadline:
        status = debugger.status()
        if status["state"] == "stopped" and status["stopId"] != crashed["stopId"]:
            debugger.invoke("continue", {"stopId": status["stopId"]})
        time.sleep(0.05)
    assert debugger.status()["state"] == "exited", debugger.status()


def main():
    with tempfile.TemporaryDirectory(prefix="apploop-debugger-") as folder:
        project = Path(folder).resolve()
        source = project / "fixture.c"
        source.write_text(SOURCE)
        executable = project / "fixture"
        subprocess.run(["/usr/bin/xcrun", "clang", "-g", "-O0", str(source), "-o", str(executable)], check=True)
        entitlements = project / "Debug.entitlements"
        entitlements.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<plist version="1.0"><dict><key>com.apple.security.get-task-allow</key><true/></dict></plist>'
        )
        subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", "--entitlements", str(entitlements),
                        str(executable)], check=True, stderr=subprocess.DEVNULL)
        source_line = next(number for number, text in enumerate(SOURCE.splitlines(), 1) if "SOURCE_BREAKPOINT" in text)
        events = queue.Queue()
        with subprocess.Popen([str(executable)], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            assert line(child) == b"ready"
            debugger = Debugger(project, child.pid, executable, events.put)
            try:
                exercise(debugger, child, events, source_line)
            finally:
                debugger.close()
                debugger.close()
                try:
                    debugger._check_identity()
                    os.kill(child.pid, signal.SIGKILL)
                except (SessionError, ProcessLookupError):
                    pass
                child.wait(timeout=3)
    print("Native lldb-dap check passed")


if __name__ == "__main__":
    main()
