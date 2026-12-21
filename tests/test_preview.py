"""Exercise the app preview transport using local stand-ins for the app."""

import socket
import struct
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from apploop.preview import Preview


class PreviewTest(unittest.TestCase):
    def test_requires_mutual_authentication_and_requests_each_frame(self):
        jpeg = b"\xff\xd8\xfffake\xff\xd9"
        with Preview() as preview, ThreadPoolExecutor(max_workers=1) as executor:
            env = preview.env
            address = ("127.0.0.1", int(env["APPLOOP_PREVIEW_PORT"]))
            proof = env["APPLOOP_PREVIEW_TOKEN"].encode("ascii")

            def app():
                with socket.create_connection(address, timeout=1) as peer:
                    peer.sendall(proof[:64])
                    with peer.makefile("rb") as incoming:
                        self.assertEqual(incoming.read(64), proof[64:])
                        for frame in (jpeg, b"", jpeg):
                            self.assertEqual(incoming.read(1), b"J")
                            peer.sendall(struct.pack("!I", len(frame)) + frame)

            with socket.create_connection(address, timeout=1) as unauthorized:
                unauthorized.sendall(b"0" * 64)
                future = executor.submit(app)
                self.assertEqual(preview.capture(lambda: False), jpeg)
                self.assertEqual(unauthorized.recv(1), b"")
                with self.assertRaises(RuntimeError):
                    preview.capture(lambda: False)
                self.assertEqual(preview.capture(lambda: False), jpeg)
                future.result(timeout=2)

    def test_rejects_oversized_truncated_and_non_jpeg_frames(self):
        for payload in (struct.pack("!I", 2**32 - 1), struct.pack("!I", 20) + b"\xff\xd8\xfffake",
                        struct.pack("!I", 5) + b"fake!", struct.pack("!I", 5) + b"\xff\xd8\xffno"):
            with self.subTest(payload=payload), Preview() as preview:
                env = preview.env
                address = ("127.0.0.1", int(env["APPLOOP_PREVIEW_PORT"]))
                proof = env["APPLOOP_PREVIEW_TOKEN"].encode("ascii")
                with socket.create_connection(address, timeout=1) as peer:
                    peer.sendall(proof[:64] + payload)
                    peer.shutdown(socket.SHUT_WR)
                    with self.assertRaises(RuntimeError):
                        preview.capture(lambda: False)

    def test_capture_times_out_and_checks_for_cancellation_while_waiting(self):
        with Preview() as preview, patch("apploop.preview._CAPTURE_TIMEOUT", 0.02):
            with self.assertRaises(RuntimeError):
                preview.capture(lambda: False)
        with Preview() as preview:
            checks = iter((False, True))
            with self.assertRaises(InterruptedError):
                preview.capture(lambda: next(checks))
