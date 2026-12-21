from __future__ import annotations

import json
import unittest
import urllib.error
import urllib.request

from apploop.login import LoginServer


def _post_json(url: str, body: bytes) -> int:
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as err:
        return err.code


class TestLoginServer(unittest.TestCase):
    def test_invalid_init_raises(self) -> None:
        with self.assertRaises(ValueError):
            LoginServer(201, "abc")
        with self.assertRaises(ValueError):
            LoginServer(True, "abc")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            LoginServer(200, 123)  # type: ignore[arg-type]

    def test_loopback_match_and_redaction(self) -> None:
        secret = "top-secret-qr-code-999"
        with LoginServer(200, secret) as srv:
            self.assertTrue(srv.url.startswith("http://127.0.0.1:"))
            self.assertTrue(srv.url.endswith("/login"))
            self.assertEqual(srv.count, 0)
            self.assertFalse(srv.matched)

            status = _post_json(srv.url, json.dumps({"code": secret}).encode("utf-8"))
            self.assertEqual(status, 200)
            self.assertEqual(srv.count, 1)
            self.assertTrue(srv.matched)

            serialized = json.dumps(srv.events)
            self.assertNotIn(secret, serialized)
            self.assertEqual(len(srv.events), 1)
            self.assertTrue(srv.events[0]["matched"])
            self.assertIsNotNone(srv.events[0]["codeDigest"])

    def test_mismatch_and_status_500(self) -> None:
        with LoginServer(500, "expected-code") as srv:
            self.assertEqual(_post_json(srv.url, json.dumps({"code": "expected-code"}).encode("utf-8")), 500)
            self.assertEqual(srv.count, 1)
            self.assertTrue(srv.matched)

            self.assertEqual(_post_json(srv.url, json.dumps({"code": "wrong-code"}).encode("utf-8")), 500)
            self.assertEqual(srv.count, 2)
            self.assertFalse(srv.matched)

    def test_wrong_route_and_malformed_json(self) -> None:
        with LoginServer(200, "ok") as srv:
            base = srv.url.rsplit("/", 2)[0]
            self.assertEqual(_post_json(f"{base}/wrong/login", b'{"code":"ok"}'), 404)
            self.assertEqual(srv.count, 0)
            self.assertFalse(srv.matched)

            self.assertEqual(_post_json(srv.url, b"not-json"), 200)
            self.assertEqual(srv.count, 1)
            self.assertFalse(srv.matched)


if __name__ == "__main__":
    unittest.main()
