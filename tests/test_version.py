import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from apploop import __version__
from apploop.mcp import SERVER_INFO


class VersionTests(unittest.TestCase):
    def test_setup_and_launchers_share_release_version(self):
        root = Path(__file__).resolve().parents[1]
        binary = str(root / "bin/apploop")
        with tempfile.TemporaryDirectory() as work:
            def run(exe, *args):
                return subprocess.check_output([exe, *args], text=True, cwd=work)
            setup = json.loads(run(binary, "--json", "setup", "--target", "directory",
                                   "--destination", work, "--apply"))
            self.assertTrue(setup["version"].startswith(__version__ + "+"))
            self.assertEqual(SERVER_INFO["version"], __version__)
            for exe in (binary, str(Path(work) / "apploop/scripts/apploop")):
                self.assertEqual(run(exe, "--version").strip(), f"apploop {__version__}")
                described = json.loads(run(exe, "--json", "describe", "--profile", "core"))
                self.assertEqual(described["version"], __version__)
