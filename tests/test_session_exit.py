import unittest
from unittest.mock import patch

from apploop.session_protocol import SessionError
from apploop.session_worker import app_alive


class AppLivenessTest(unittest.TestCase):
    @patch("apploop.session_worker.os.kill")
    def test_probe_uses_only_signal_zero(self, kill):
        self.assertTrue(app_alive(123))
        kill.assert_called_once_with(123, 0)
        kill.side_effect = ProcessLookupError()
        self.assertFalse(app_alive(123))
        kill.side_effect = PermissionError()
        self.assertTrue(app_alive(123))

    @patch("apploop.session_worker.os.kill")
    def test_invalid_pid_never_probed(self, kill):
        for pid in (None, True, 0, 1, -1, "123"):
            with self.subTest(pid=pid), self.assertRaises(SessionError):
                app_alive(pid)
        kill.assert_not_called()
