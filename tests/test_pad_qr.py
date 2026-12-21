"""The optional QR renderer receives short-lived link data through a pipe."""
import base64
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from apploop.pad_qr import data_uri


class PairingCodeTests(unittest.TestCase):
    @patch("apploop.pad_qr.subprocess.run")
    def test_pipe_only(self, run):
        png = b"\x89PNG\r\n\x1a\nexample"
        run.return_value.stdout = png
        example = "http://127.0.0.1:1234/#token=example"
        self.assertEqual(data_uri(example), "data:image/png;base64," + base64.b64encode(png).decode())
        args, options = run.call_args
        self.assertNotIn(example, str(args))
        self.assertTrue(Path(args[0][-1]).is_file())
        self.assertEqual(options["input"], example.encode())
        self.assertIs(options["stderr"], subprocess.DEVNULL)
        self.assertGreater(options["timeout"], 0)

    @patch("apploop.pad_qr.subprocess.run")
    def test_copy_link_fallback(self, run):
        self.assertIsNone(data_uri("a" * 257))
        run.assert_not_called()
        run.return_value.stdout = b"untrusted output"
        self.assertIsNone(data_uri("example"))
        run.side_effect = subprocess.TimeoutExpired("swift", 8)
        self.assertIsNone(data_uri("example"))
