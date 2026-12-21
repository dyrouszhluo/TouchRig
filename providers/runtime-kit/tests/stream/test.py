import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time


class Peer:
    def __init__(self, connection):
        self.connection = connection
        self.buffer = bytearray()

    def read(self):
        while b"\n" not in self.buffer:
            data = self.connection.recv(8192)
            if not data:
                raise EOFError
            self.buffer.extend(data)
            assert len(self.buffer) <= 262_144 + 8192
        line, _, self.buffer = self.buffer.partition(b"\n")
        assert len(line) <= 262_144
        return json.loads(line)

    def write(self, frame):
        self.connection.sendall(json.dumps(frame, separators=(",", ":")).encode() + b"\n")

    def until(self, predicate):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            frame = self.read()
            if predicate(frame):
                return frame
        raise AssertionError("timed out waiting for a runtime frame")

    def get(self, kind):
        return self.until(lambda frame: frame["type"] == kind)

    def request(self, request_id, action, **params):
        self.write({"type": "request", "id": request_id, "action": action, "params": params})

    def reply(self, request_id):
        return self.until(lambda frame: frame["type"] == "reply" and frame["id"] == request_id)

    def exchange(self, request_id, action, *, state_count, **params):
        self.request(request_id, action, **params)
        reply = None
        states = []
        while reply is None or len(states) < state_count:
            frame = self.until(lambda frame: frame["type"] in ("state", "reply"))
            if frame["type"] == "state":
                states.append(frame)
            else:
                assert reply is None and frame["id"] == request_id and frame["ok"]
                reply = frame
        assert len(states) == state_count
        return states

    def assert_closed(self, *, allow_heartbeat=False):
        while True:
            try:
                frame = self.read()
            except (EOFError, ConnectionResetError):
                return
            assert allow_heartbeat and frame["type"] == "heartbeat"


def exercise(listener, process, key):
    nonces = set()
    process_instance = None

    def accept(*, valid=True):
        nonlocal process_instance
        connection, addr = listener.accept()
        assert addr[0] == "127.0.0.1"
        connection.settimeout(8)
        peer = Peer(connection)
        hello = peer.read()
        assert set(hello) == {"type", "version", "platform", "appId", "pid", "processInstance", "nonce"}
        assert hello["type"] == "hello" and hello["platform"] == "ios" and hello["version"] == 1
        assert hello["appId"] == "dev.apploop.runtime-stream-test" and hello["pid"] == process.pid
        assert re.fullmatch(r"[0-9a-f]{32}", hello["processInstance"])
        assert re.fullmatch(r"[0-9a-f]{32}", hello["nonce"]) and hello["nonce"] not in nonces
        nonces.add(hello["nonce"])
        if process_instance is None:
            process_instance = hello["processInstance"]
        assert process_instance == hello["processInstance"]

        nonce = secrets.token_hex(16)
        transcript = f'{hello["nonce"]}:{nonce}:{process_instance}:{process.pid}:ios:{hello["appId"]}'

        def proof(side):
            return hmac.new(key.encode("ascii"), f"{side}:{transcript}".encode(), hashlib.sha256).hexdigest()

        # A valid challenge is split to exercise stream framing across TCP reads.
        challenge = json.dumps({"type": "challenge", "nonce": nonce, "proof": proof("host") if valid else "0" * 64})
        connection.sendall(challenge[:13].encode())
        time.sleep(0.01)
        connection.sendall(challenge[13:].encode() + b"\n")
        if not valid:
            peer.assert_closed()
            connection.close()
            return None
        assert peer.read() == {"type": "auth", "proof": proof("app")}
        return peer

    accept(valid=False)
    peer = accept()
    initial = peer.read()
    assert initial["type"] == "state" and initial["seq"] == 1
    assert initial["snapshot"]["storage"] == {"count": 0, "mutations": 0}
    peer.request("1" * 32, "inspect")
    assert peer.reply("1" * 32)["snapshot"] == initial["snapshot"]

    states = peer.exchange("2" * 32, "perform", name="burst", state_count=4)
    assert [frame["snapshot"]["storage"]["count"] for frame in states] == [1, 2, 3, 3]
    assert [frame["seq"] for frame in states] == [2, 3, 4, 5]

    mock, = peer.exchange("3" * 32, "mock", endpoint="profile", outcome="success", state_count=1)
    assert mock["seq"] == 6 and mock["snapshot"]["network"]["profile"]["outcome"] == "success"
    fetch_id = "4" * 32
    states = peer.exchange(fetch_id, "perform", name="fetch", state_count=10)
    assert [state["seq"] for state in states] == list(range(7, 17))
    fetched = states[-1]
    assert fetched["snapshot"]["network"]["profile"]["hits"] == 1
    logs = fetched["snapshot"]["logs"]
    assert [row["event"] for row in logs] == [
        "network.request.started", "profile.fetched", "callback.unbound", "storage.save.succeeded",
        "storage.save.failed", "storage.readback", "network.request.completed", "callback.done",
    ]
    assert [row.get("traceId") for row in logs] == [
        fetch_id, fetch_id, None, fetch_id, fetch_id, fetch_id, fetch_id, None,
    ]
    assert logs[0]["fields"] == {"endpoint": "profile"}
    assert logs[3]["fields"] == logs[4]["fields"] == {"storageKey": "count"}
    assert logs[5]["fields"] == {"storageKey": "count", "matched": False}
    completed = logs[6]["fields"].copy()
    assert 0 <= completed.pop("latencyMs") <= 3_600_000
    assert completed == {
        "endpoint": "profile", "statusClass": "2xx", "retries": 100,
        "cancelled": False, "mockMatched": True,
    }
    assert "private" not in json.dumps(fetched)

    peer.request("5" * 32, "perform", name="unregistered")
    failed = peer.reply("5" * 32)
    assert failed == {"type": "reply", "id": "5" * 32, "ok": False, "error": {"code": "UNKNOWN_ACTION"}}

    baseline = peer.get("heartbeat")["tick"]
    peer.request("6" * 32, "perform", name="stall")
    ticks = [peer.get("heartbeat")["tick"] for _ in range(3)]
    assert ticks[0] >= baseline and ticks[0] == ticks[1] == ticks[2]
    # Drop the connection while the app is completing the action.
    peer.connection.close()

    peer = accept()
    reconnected = peer.read()
    assert reconnected["type"] == "state" and reconnected["seq"] > fetched["seq"]
    assert reconnected["snapshot"]["storage"] == {"count": 3, "mutations": 1}
    peer.request("6" * 32, "perform", name="stall")
    assert peer.reply("6" * 32)["error"] == {"code": "DUPLICATE_REQUEST"}
    peer.request("7" * 32, "inspect")
    assert peer.reply("7" * 32)["snapshot"] == reconnected["snapshot"]
    peer.until(lambda frame: frame["type"] == "heartbeat" and frame["tick"] > ticks[-1])

    # A bounded receiver closes on an oversized unterminated frame, then reconnects.
    peer.connection.sendall(b" " * 16_385)
    peer.assert_closed(allow_heartbeat=True)
    peer.connection.close()
    peer = accept()
    fresh = peer.read()
    assert fresh["seq"] > reconnected["seq"] and fresh["snapshot"] == reconnected["snapshot"]

    reset, = peer.exchange("8" * 32, "reset", state_count=1)
    assert reset["snapshot"]["storage"]["count"] == 0
    assert not reset["snapshot"]["logs"] and reset["snapshot"]["network"]["profile"]["hits"] == 0
    _, stopping = peer.exchange("9" * 32, "perform", name="stop", state_count=2)
    assert stopping["seq"] > reset["seq"]
    assert stopping["snapshot"]["logs"] == [{
        "sequence": logs[-1]["sequence"] + 1, "traceId": "9" * 32,
        "level": "info", "event": "callback.done", "fields": {},
    }]
    peer.assert_closed(allow_heartbeat=True)
    peer.connection.close()
    listener.settimeout(0.5)
    try:
        listener.accept()
    except socket.timeout:
        pass
    else:
        raise AssertionError("the runtime reconnected after stop")


def main():
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(8)
        key = secrets.token_hex(32)
        env = {
            **os.environ,
            "APPLOOP_RUNTIME": "1",
            "APPLOOP_STREAM_PORT": str(listener.getsockname()[1]),
            "APPLOOP_STREAM_KEY": key,
        }
        with subprocess.Popen([sys.argv[1]], env=env) as process:
            try:
                exercise(listener, process, key)
            finally:
                process.terminate()
    print("RuntimeKit stream tests passed")


if __name__ == "__main__":
    main()
