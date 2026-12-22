from contextlib import contextmanager
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from apploop import runtime_bridge
from apploop.session_protocol import SessionError


class RuntimeBridgeTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        docs = Path(temp.name)
        meta = docs.stat()
        self.worker = SimpleNamespace(docs=docs, docs_identity=(meta.st_dev, meta.st_ino),
                                      _check_docs=Mock(), check_app=Mock())
        self.mailbox = docs / "AppLoopRuntime"
        self.mailbox.mkdir()
        (self.mailbox / "ready.json").write_text('{"version": 1}')
        self.response = self.mailbox / "response.json"
        self.elapsed = 0
        clock = SimpleNamespace(monotonic=lambda: self.elapsed, sleep=self.advance_clock)
        clock_patch = patch.object(runtime_bridge, "time", clock)
        clock_patch.start()
        self.addCleanup(clock_patch.stop)

    def advance_clock(self, duration):
        self.elapsed += duration

    def request(self):
        args = {"requestId": "inspect-test", "operation": "inspect", "params": {}}
        return runtime_bridge.request(self.worker, "runtime", args)

    @contextmanager
    def replace_response_during_fstat(self, *, at_deadline=False):
        self.response.write_text('{"id": "stale"}')
        stale_inode = self.response.stat().st_ino
        original_fstat = os.fstat
        original_replace = os.replace
        snapshot = {"route": "home", "login": {"status": "signed-out", "alias": None},
                    "storage": {}, "network": {}, "logs": [], "actions": []}

        def fstat(fd):
            meta = original_fstat(fd)
            if meta.st_ino == stale_inode and meta.st_nlink == 1:
                # The host opened the old receipt while the SDK was publishing its replacement.
                request = json.loads((self.mailbox / "request.json").read_text())
                replacement = self.mailbox / "response.tmp"
                replacement.write_text(json.dumps({"id": request["id"], "ok": True, "snapshot": snapshot}))
                original_replace(replacement, self.response)
                if at_deadline:
                    self.elapsed = 5
                meta = original_fstat(fd)
                self.assertEqual(meta.st_nlink, 0)
            return meta

        with patch.object(runtime_bridge.os, "fstat", side_effect=fstat):
            with patch.object(runtime_bridge.os, "replace", wraps=original_replace) as publications:
                yield snapshot, publications

    def test_retries_atomically_replaced_response_without_republishing_request(self):
        with self.replace_response_during_fstat() as (snapshot, publications):
            result = self.request()

        self.assertEqual(result, {"layer": "runtime-kit", "operation": "inspect", "snapshot": snapshot})
        self.assertEqual(sum(call.args[1] == "request.json" for call in publications.call_args_list), 1)

    def test_response_replacement_does_not_extend_request_deadline(self):
        with self.replace_response_during_fstat(at_deadline=True), self.assertRaises(SessionError) as raised:
            self.request()
        self.assertEqual(raised.exception.code, "SDK_NO_RECEIPT")

    def test_rejects_hard_linked_response(self):
        target = self.mailbox / "target.json"
        target.write_text("{}")
        os.link(target, self.response)

        with self.assertRaises(SessionError) as raised:
            self.request()
        self.assertEqual(raised.exception.code, "SDK_UNAVAILABLE")

    def test_rejects_symlinked_response(self):
        target = self.mailbox / "target.json"
        target.write_text("{}")
        self.response.symlink_to(target)

        with self.assertRaises(SessionError) as raised:
            self.request()
        self.assertEqual(raised.exception.code, "SDK_UNAVAILABLE")
