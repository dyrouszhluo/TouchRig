"""Exercise the frozen iOS frame transport without a running Simulator."""

import base64
import copy
import json
import socket
import struct
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from apploop.preview import Preview

# The client validates the JPEG envelope and SOF dimensions without decoding.
JPEG_HEADER = b"\xff\xd8\xff\xc0\x00\x0b\x08\x00\x40\x00\x20\x01\x01\x11\x00\xff\xd9"


def inspection():
    return {
        "mimeType": "image/jpeg",
        "data": base64.b64encode(JPEG_HEADER).decode("ascii"),
        "width": 320,
        "height": 640,
        "unit": "pt",
        "nodes": [
            {
                "index": 0, "parent": None, "class": "UIWindow", "bounds": [0, 0, 320, 640],
                "clickable": False, "enabled": True, "scrollable": False,
            },
            {
                "index": 1, "parent": 0, "class": "UIButton", "bounds": [20, 30.5, 110, 68],
                "clickable": True, "enabled": True, "scrollable": False,
                "identifier": "continueButton", "label": "下一步",
            },
        ],
        "truncated": False,
        "consistency": "sameTurn",
        "capturedAt": 1797868800000,
    }


class IOSFrameTest(unittest.TestCase):
    def fake_app(self, preview, *responses, on_request=None):
        env = preview.env
        address = ("127.0.0.1", int(env["APPLOOP_PREVIEW_PORT"]))
        proof = env["APPLOOP_PREVIEW_TOKEN"].encode("ascii")
        with socket.create_connection(address, timeout=2) as peer, peer.makefile("rb") as incoming:
            peer.sendall(proof[:64])
            self.assertEqual(incoming.read(64), proof[64:])
            for opcode, response in responses:
                self.assertEqual(incoming.read(1), opcode)
                if on_request is not None:
                    on_request()
                if response is not None:
                    peer.sendall(response)
                else:
                    self.assertEqual(incoming.read(1), b"")

    def response(self, data):
        return struct.pack("!I", len(data)) + data

    def test_freeze_and_preview_share_authenticated_connection(self):
        frame = inspection()
        with Preview() as preview, ThreadPoolExecutor() as pool:
            fake = pool.submit(
                self.fake_app, preview,
                (b"F", self.response(json.dumps(frame).encode())),
                (b"J", self.response(JPEG_HEADER)),
                (b"F", self.response(b"")),
                (b"J", self.response(JPEG_HEADER)),
            )
            self.assertEqual(preview.freeze(lambda: False), frame)
            self.assertEqual(preview.capture(lambda: False), JPEG_HEADER)
            with self.assertRaisesRegex(RuntimeError, "inspection frame is unavailable"):
                preview.freeze(lambda: False)
            self.assertEqual(preview.capture(lambda: False), JPEG_HEADER)
            fake.result(timeout=2)

    def test_rejects_bad_payload_or_length(self):
        for response in (
            self.response(b"\xff"),
            self.response(b'{"unit":"pt","unit":"pt"}'),
            self.response(b"[" * 4000),
            struct.pack("!I", 2**32 - 1),
            struct.pack("!I", 20) + b"{}",
        ):
            with self.subTest(response=response[:12]), Preview() as preview, ThreadPoolExecutor() as pool:
                fake = pool.submit(self.fake_app, preview, (b"F", response))
                with self.assertRaisesRegex(RuntimeError, "inspection frame is unavailable"):
                    preview.freeze(lambda: False)
                fake.result(timeout=2)

    def test_rejects_malformed_inspection_metadata(self):
        base = inspection()
        frames = [
            dict(base, width=float("nan")),
            dict(base, height=True),
            dict(base, unit="px"),
            dict(base, consistency="coincident"),
            dict(base, capturedAt=True),
            dict(base, nodes=base["nodes"] * 176),
            dict(base, data="data:image/jpeg;base64," + base["data"]),
            dict(base, data=base64.b64encode(JPEG_HEADER.replace(b"\x00\x40", b"\xff\xff")).decode()),
        ]
        for patch in (
            {"index": 2}, {"parent": 1}, {"bounds": [20, 10, 321, 20]},
            {"bounds": [20, 10, 21, float("inf")]}, {"clickable": 1},
            {"label": "an\x00injected\nline"}, {"identifier": "operator@example.com"},
            {"identifier": "aa840e0c-fc56-4cef-b87a-1c1607f22367"}, {"value": "private"},
        ):
            frame = copy.deepcopy(base)
            frame["nodes"][1].update(patch)
            frames.append(frame)
        for frame in frames:
            with self.subTest(frame=frame), Preview() as preview, ThreadPoolExecutor() as pool:
                fake = pool.submit(self.fake_app, preview, (b"F", self.response(json.dumps(frame).encode())))
                with self.assertRaisesRegex(RuntimeError, "inspection frame is unavailable"):
                    preview.freeze(lambda: False)
                fake.result(timeout=2)

    def test_cancellation_during_freeze_closes_peer(self):
        sent = threading.Event()
        with Preview() as preview, ThreadPoolExecutor() as pool:
            fake = pool.submit(
                self.fake_app, preview, (b"F", None), on_request=sent.set,
            )
            with self.assertRaises(InterruptedError):
                preview.freeze(sent.is_set)
            fake.result(timeout=2)
            self.assertIsNone(preview._peer)


if __name__ == "__main__":
    unittest.main()
