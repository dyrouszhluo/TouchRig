import unittest
from unittest.mock import patch

from apploop.session_protocol import SessionError
from apploop.session_worker import app_alive


class AppLivenessTest(unittest.TestCase):
    @patch("apploop.app_exit.has_exited", return_value=False)
    @patch("apploop.app_exit.os.kill")
    def test_probe_uses_only_signal_zero(self, kill, exited):
        self.assertTrue(app_alive(123))
        kill.assert_called_once_with(123, 0)
        exited.assert_called_once_with(123)
        exited.return_value = True
        self.assertFalse(app_alive(123))
        exited.reset_mock()
        exited.return_value = False
        kill.side_effect = ProcessLookupError()
        self.assertFalse(app_alive(123))
        exited.assert_not_called()
        kill.side_effect = PermissionError()
        self.assertTrue(app_alive(123))

    @patch("apploop.app_exit.has_exited")
    @patch("apploop.app_exit.os.kill")
    def test_invalid_pid_never_probed(self, kill, exited):
        for pid in (None, True, 0, 1, -1, "123"):
            with self.subTest(pid=pid), self.assertRaises(SessionError):
                app_alive(pid)
        kill.assert_not_called()
        exited.assert_not_called()
