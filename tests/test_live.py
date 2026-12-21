import json
import os
import socket
import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from apploop import live


PRODUCER_CREDENTIALS = tuple(
    prefix + key
    for prefix in ("", "SIMCTL_CHILD_")
    for key in ("APPLOOP_MEDIA_TOKEN", "APPLOOP_STREAM_TOKEN", "APPLOOP_STREAM_KEY")
)

HOST = """\
import struct
import sys
import time

args = sys.argv[1:]
if args == ["devices"]:
    print('{"camera":{"available":true,"authorization":"notDetermined"},'
          '"microphone":{"available":false,"authorization":"restricted"}}')
    sys.exit()
assert args.pop(0) == "stream"
assert "--allow-device" in args if "device" in args else "--allow-device" not in args
if "--allow-device" in args:
    args.remove("--allow-device")
options = dict(zip(args[::2], args[1::2]))
seed = int(options["--seed"])
if seed == 88:
    sys.stderr.write('{"code":"permission_denied","message":"private path"}')
    sys.exit(3)
if seed in (98, 99):
    os.write(1, struct.pack(">cI", b"A", 32001))
    if seed == 98:
        time.sleep(10)
    sys.exit()
for offset in range(2):
    for option, tag, count in (("--camera", b"V", 640 * 480 * 4), ("--microphone", b"A", 4)):
        if options[option] != "off":
            wire = struct.pack(">cI", tag, count) + bytes([seed + offset]) * count
            with os.fdopen(1, "wb", closefd=False) as stdout:
                stdout.write(wire)
        time.sleep(0.03)
if seed == 3:
    sys.stderr.write('{"audioHostDropped":2}')
if seed == 10:
    time.sleep(30)
"""


def receive(client, size):
    data = bytearray()
    while len(data) < size:
        block = client.recv(size - len(data))
        if not block:
            raise EOFError
        data.extend(block)
    return bytes(data)


def frame(client):
    tag, size = struct.unpack(">cI", receive(client, 5))
    return tag, receive(client, size)


def wait_for(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("relay did not reach the expected state")
        time.sleep(0.01)


class TestLiveRelay(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="apploop-relay-test-")
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.host = self.path / "host"
        self.host.write_text(
            f"#!{sys.executable}\nimport os\n"
            f"assert os.environ.keys().isdisjoint({PRODUCER_CREDENTIALS!r})\n"
            + HOST
        )
        self.host.chmod(0o700)
        self.documents = self.path / "Documents"
        self.documents.mkdir()
        env = patch.dict(os.environ, {
            "APPLOOP_HOME": temp.name, **dict.fromkeys(PRODUCER_CREDENTIALS, "never inherited"),
        })
        self.addCleanup(env.stop)
        env.start()

    def connect(self, relay, token=None):
        env = relay.env
        client = socket.create_connection(("127.0.0.1", int(env["APPLOOP_MEDIA_PORT"])), timeout=2)
        self.addCleanup(client.close)
        greeting = f"APPLOOP/2 {token or env['APPLOOP_MEDIA_TOKEN']}\n".encode("ascii")
        client.sendall(greeting[:13])
        client.sendall(greeting[13:])
        return client

    def authenticate(self, relay):
        client = self.connect(relay)
        tag, payload = frame(client)
        self.assertEqual(tag, b"G")
        return client, struct.unpack(">Q", payload)[0]

    def receipt(self, kind, connection, *, delivered=0, dropped=0, received=None, ready=True, **diagnostics):
        name = self.documents / f"apploop-{kind}.json"
        scratch = name.with_suffix(".tmp")
        scratch.write_text(json.dumps(
            {"connection": connection, "ready": ready, "delivered": delivered, "dropped": dropped,
             "received": delivered + dropped if received is None else received, **diagnostics}
        ))
        scratch.replace(name)

    def test_authenticated_forwarding_and_generation_scoped_receipts(self):
        with live.Relay(self.host, self.documents) as relay:
            relay.start({"camera": "synthetic", "microphone": "synthetic", "seed": 3})
            with self.connect(relay, "a" * 64) as intruder:
                self.assertEqual(intruder.recv(1), b"")
            client, connection = self.authenticate(relay)
            self.receipt("camera", connection, delivered=2)
            self.receipt("audio", connection, delivered=1, dropped=1,
                         queueDropped=1, disconnectDropped=0, deliveryDropped=0)
            self.assertEqual(frame(client), (b"V", bytes([3]) * (640 * 480 * 4)))
            self.assertEqual(frame(client), (b"A", b"\x03" * 4))
            self.assertEqual(frame(client), (b"V", bytes([4]) * (640 * 480 * 4)))
            self.assertEqual(frame(client), (b"A", b"\x04" * 4))
            wait_for(lambda: not relay.status()["active"])
            status = relay.status()
            self.assertNotIn("error", status)
            self.assertEqual(status["generation"], 1)
            self.assertEqual((status["videoFrames"], status["videoDelivered"]), (2, 2))
            self.assertEqual((status["audioPackets"], status["audioDelivered"], status["audioDropped"]), (2, 1, 1))
            self.assertEqual(status["audioReceived"], 2)
            self.assertEqual(status["audioHostDropped"], 2)
            self.assertEqual(status["audioQueueDropped"], 1)
            self.assertEqual(status["audioDisconnectDropped"], 0)
            self.assertEqual(status["audioDeliveryDropped"], 0)
            self.assertEqual(client.recv(1), b"")
            self.assertEqual(sorted(path.suffix for path in self.documents.iterdir()), [".json", ".json"])

            relay.start({"microphone": "synthetic", "seed": 7})
            client, new_connection = self.authenticate(relay)
            self.assertNotEqual(connection, new_connection)
            self.assertEqual(frame(client), (b"A", b"\x07" * 4))
            self.assertEqual(frame(client), (b"A", b"\x08" * 4))
            self.receipt("audio", new_connection, delivered=True)
            wait_for(lambda: not relay.status()["active"])
            status = relay.status()
            self.assertEqual(status["generation"], 2)
            self.assertEqual(status["audioDelivered"], 0)
            self.assertEqual(status["audioHostDropped"], 0)
            self.assertEqual(status["audioQueueDropped"], 0)
            self.assertEqual(status["videoFrames"], 0)
            self.assertEqual(status["error"]["code"], "media_not_delivered")

    def draining_relay(self):
        relay = live.Relay(self.host, self.documents)
        relay._media.update(microphone="synthetic", audioPackets=2)
        peer = live._Peer(None, 17)
        self.receipt("audio", peer.number, received=2, delivered=1)
        return relay, peer

    def test_final_receipt_can_arrive_after_the_host_exits(self):
        relay, peer = self.draining_relay()
        clock = [0.0]
        def wait(_interval):
            clock[0] += 0.4
            if clock[0] >= 0.8:
                self.receipt("audio", peer.number, received=2, delivered=2)
        with patch.object(live.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(relay._cancel, "wait", side_effect=wait):
            relay._drain(peer, relay._media)
        self.assertEqual(relay._media["audioDelivered"], 2)

    def test_bad_drop_breakdown_does_not_change_valid_aggregate(self):
        relay, peer = self.draining_relay()
        self.receipt("audio", peer.number, received=2, delivered=1, dropped=1,
                     queueDropped=2, disconnectDropped=0, deliveryDropped=0)
        relay._update_counts(relay._receipts(peer))
        self.assertEqual(relay._media["audioDropped"], 1)
        self.assertEqual(relay._media["audioQueueDropped"], 0)

    def test_missing_final_receipt_is_not_an_unreported_success_or_an_invented_drop(self):
        relay, peer = self.draining_relay()
        with patch.object(live, "_DRAIN_TIMEOUT", 0), self.assertRaises(live._StreamError) as failure:
            relay._drain(peer, relay._media)
        self.assertEqual(failure.exception.payload["code"], "media_receipts_incomplete")
        self.assertEqual((relay._media["audioDelivered"], relay._media["audioDropped"]), (1, 0))

    def test_switch_disconnects_old_client_and_stops_host(self):
        with live.Relay(self.host, self.documents) as relay:
            client, old_connection = self.authenticate(relay)
            relay.start({"microphone": "synthetic", "seed": 10})
            self.assertEqual(frame(client), (b"A", b"\x0a" * 4))
            self.assertEqual(frame(client), (b"A", b"\x0b" * 4))
            relay.start({"microphone": "synthetic", "seed": 1})
            self.assertEqual(client.recv(1), b"")
            client, new_connection = self.authenticate(relay)
            self.assertNotEqual(old_connection, new_connection)
            self.assertEqual(frame(client), (b"A", b"\x01" * 4))
            relay.stop()
            self.assertFalse(relay.status()["active"])

    def test_device_requires_matching_readiness_and_an_exclusive_lease(self):
        first = live.Relay(self.host, self.documents)
        other_documents = self.path / "Other"
        other_documents.mkdir()
        second = live.Relay(self.host, other_documents)
        with first, second:
            client, connection = self.authenticate(first)
            _, second_connection = self.authenticate(second)
            with self.assertRaises(ValueError):
                first.start({"microphone": "device", "allowDevice": 1})
            first.start({"microphone": "device", "allowDevice": True, "seed": 10})
            self.receipt("audio", second_connection)
            client.settimeout(0.15)
            with self.assertRaises(socket.timeout):
                client.recv(1)
            self.receipt("audio", connection)
            client.settimeout(2)
            self.assertEqual(frame(client), (b"A", b"\x0a" * 4))
            (other_documents / "apploop-audio.json").write_text(json.dumps(
                {"connection": second_connection, "ready": True, "delivered": 0, "dropped": 0, "received": 0}
            ))
            second.start({"microphone": "device", "allowDevice": True})
            wait_for(lambda: not second.status()["active"])
            self.assertEqual(second.status()["error"]["code"], "device_busy")
            self.receipt("audio", connection, ready=False)
            wait_for(lambda: not first.status()["active"])
            self.assertEqual(first.status()["error"]["code"], "media_not_ready")
            client, second_connection = self.authenticate(second)
            (other_documents / "apploop-audio.json").write_text(json.dumps(
                {"connection": second_connection, "ready": True, "delivered": 0, "dropped": 0, "received": 0}
            ))
            second.start({"microphone": "device", "allowDevice": True})
            self.assertEqual(frame(client), (b"A", b"\x01" * 4))

    def test_missing_peer_and_invalid_record(self):
        with live.Relay(self.host, self.documents) as relay, patch.object(live, "_CONNECT_TIMEOUT", 0.1):
            relay.start({"microphone": "synthetic"})
            wait_for(lambda: not relay.status()["active"])
            self.assertEqual(relay.status()["error"]["code"], "stream_not_connected")
            client, _ = self.authenticate(relay)
            relay.start({"microphone": "synthetic", "seed": 99})
            self.assertEqual(client.recv(1), b"")
            wait_for(lambda: not relay.status()["active"])
            self.assertEqual(relay.status()["error"]["code"], "invalid_stream_frame")

    def test_group_signal_race_preserves_frame_error_and_stops_live_child(self):
        with live.Relay(self.host, self.documents) as relay, patch("os.killpg", side_effect=PermissionError) as kill:
            client, _ = self.authenticate(relay)
            relay.start({"microphone": "synthetic", "seed": 98})
            self.assertEqual(client.recv(1), b"")
            wait_for(lambda: not relay.status()["active"])
            self.assertEqual(relay.status()["error"]["code"], "invalid_stream_frame")
            kill.assert_called()

    def test_host_error_is_typed_without_forwarding_native_diagnostics(self):
        with live.Relay(self.host, self.documents) as relay:
            _, _ = self.authenticate(relay)
            relay.start({"microphone": "synthetic", "seed": 88})
            wait_for(lambda: not relay.status()["active"])
            error = relay.status()["error"]
            self.assertEqual(error["code"], "permission_denied")
            self.assertNotIn("private path", error["message"])

    def test_devices_report_has_typed_fields(self):
        with patch.object(live, "prepare", return_value=self.host):
            self.assertEqual(live.devices(), {
                "ok": True, "exitCode": 0,
                "camera": {"available": True, "authorization": "notDetermined"},
                "microphone": {"available": False, "authorization": "restricted"},
            })


if __name__ == "__main__":
    unittest.main()
