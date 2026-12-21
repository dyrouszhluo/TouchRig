"""Bounded stdio transport for the Xcode debug adapter."""

from __future__ import annotations

import json
import os
import re
import select
import subprocess
import threading
import time

from .session_protocol import SessionError


MAX_FRAME = 2 * 1024 * 1024
MAX_HEADER = 1024


def transport_error():
    return SessionError("DEBUGGER_UNAVAILABLE", "The LLDB adapter connection closed.", 3)


def timeout_error():
    return SessionError("DEBUGGER_TIMEOUT", "The LLDB adapter did not respond in time.", 3)


def read_message(stream):
    headers = {}
    remaining = MAX_HEADER
    while True:
        line = stream.readline(remaining + 1)
        if line == b"\r\n":
            break
        if not line or len(line) > remaining or not line.endswith(b"\r\n"):
            raise ValueError("Invalid DAP header")
        remaining -= len(line)
        name, separator, value = line[:-2].partition(b":")
        name = name.lower()
        if not separator or name in headers:
            raise ValueError("Invalid DAP header")
        headers[name] = value.strip()
    size = headers.get(b"content-length", b"")
    if not re.fullmatch(rb"[0-9]{1,7}", size) or not 1 <= int(size) <= MAX_FRAME:
        raise ValueError("Invalid DAP frame size")
    body = stream.read(int(size))
    if len(body) != int(size):
        raise ValueError("Truncated DAP frame")
    message = json.loads(body)
    if type(message) is not dict:
        raise ValueError("Invalid DAP message")
    return message


class Adapter:
    def __init__(self, on_event, on_close):
        env = os.environ.copy()
        env.pop("LLDBDAP_LOG", None)
        env.pop("LLDB_DAP_LOG", None)
        try:
            self.process = subprocess.Popen(
                ["/usr/bin/xcrun", "lldb-dap"], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                cwd="/", env=env, start_new_session=True,
            )
        except OSError:
            raise transport_error() from None
        self._on_event = on_event
        self._on_close = on_close
        self._condition = threading.Condition()
        self._pending = {}
        self._next_seq = 1
        self._closed = False
        self._broken = False
        self._reader = threading.Thread(target=self._read, name="lldb-dap-reader", daemon=True)
        os.set_blocking(self.process.stdin.fileno(), False)

    def start(self):
        self._reader.start()

    def _read(self):
        try:
            while True:
                message = read_message(self.process.stdout)
                kind = message.get("type")
                if kind == "response":
                    seq = message.get("request_seq")
                    with self._condition:
                        if type(seq) is int and seq in self._pending:
                            self._pending[seq] = message
                            self._condition.notify_all()
                elif kind == "event":
                    body = message.get("body")
                    self._on_event(message.get("event"), body if type(body) is dict else {})
                elif kind == "request":
                    # Clients advertise no reverse requests, including runInTerminal.
                    break
        except (OSError, ValueError, RecursionError):
            pass
        finally:
            with self._condition:
                self._broken = True
                self._condition.notify_all()
                expected = self._closed
            if not expected:
                self._on_close()
                self._stop_process()

    def send(self, command, arguments, deadline):
        with self._condition:
            if self._broken or self._closed:
                raise transport_error()
            seq = self._next_seq
            self._next_seq += 1
            self._pending[seq] = None
        payload = json.dumps({"seq": seq, "type": "request", "command": command,
                              "arguments": arguments}, separators=(",", ":")).encode("utf-8")
        frame = memoryview(f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii") + payload)
        try:
            fd = self.process.stdin.fileno()
            while frame:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([], [fd], [], remaining)[1]:
                    raise timeout_error()
                try:
                    frame = frame[os.write(fd, frame):]
                except BlockingIOError:
                    continue
        except (OSError, ValueError):
            self.cancel(seq)
            raise transport_error() from None
        except SessionError:
            self.cancel(seq)
            raise
        return seq

    def peek(self, seq):
        with self._condition:
            return self._pending.get(seq)

    def cancel(self, seq):
        with self._condition:
            self._pending.pop(seq, None)

    def receive(self, seq, command, deadline):
        with self._condition:
            try:
                while True:
                    message = self._pending.get(seq)
                    if message is not None:
                        if message.get("command") != command or message.get("success") is not True:
                            raise SessionError("DEBUGGER_REQUEST_FAILED", f"LLDB could not complete {command}.", 3)
                        body = message.get("body")
                        return body if type(body) is dict else {}
                    if self._broken or self._closed:
                        raise transport_error()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise timeout_error()
                    self._condition.wait(remaining)
            finally:
                self._pending.pop(seq, None)

    def request(self, command, arguments, deadline):
        return self.receive(self.send(command, arguments, deadline), command, deadline)

    def _stop_process(self):
        if self.process.poll() is None:
            try:
                self.process.terminate()
                self.process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=0.5)
            except ProcessLookupError:
                pass

    def close(self):
        with self._condition:
            self._closed = True
            self._condition.notify_all()
        self._stop_process()
        self.process.stdin.close()
        if self._reader.ident is not None:
            self._reader.join(timeout=0.5)
        if not self._reader.is_alive():
            self.process.stdout.close()
