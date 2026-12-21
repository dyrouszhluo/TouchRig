"""Exercise the Finder launcher without opening a browser or running a simulator."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

LAUNCH = Path(__file__).resolve().parents[1] / "skills/apploop/AppLoop Studio.command"


class LauncherTest(unittest.TestCase):
    def test_demo_folder_and_explicit_project(self):
        with tempfile.TemporaryDirectory(prefix="studio 中文 ") as temp:
            root = Path(temp)
            command = root / LAUNCH.name
            shutil.copy2(LAUNCH, command)
            (root / "scripts").mkdir()
            stub = root / "scripts/apploop"
            stub.write_text("#!/bin/sh\n" + """printf '%s\\n' "$@"\n""")
            stub.chmod(0o700)
            env = {**os.environ, "APPLOOP_HOME": str(root / "state")}

            def run(*args):
                return subprocess.run([command, *args], cwd=root.parent, env=env,
                                      capture_output=True, text=True, timeout=5)

            workspace = root / "state/Studio"
            demo = run()
            self.assertEqual(demo.returncode, 0, demo.stderr)
            self.assertTrue(workspace.is_dir())
            self.assertEqual(demo.stdout.splitlines()[-3:], ["canvas", "--project", str(workspace)])
            self.assertEqual(run(root).stdout.splitlines()[-3:], ["canvas", "--project", str(root)])
            self.assertEqual(run(root / "missing").returncode, 2)
            self.assertEqual(run(root, root).returncode, 2)
            pencil = LAUNCH.with_name("AppLoop Pencil.command")
            command = root / pencil.name
            shutil.copy2(pencil, command)
            for paths, directory in (([], workspace), ([root], root)):
                result = run(*paths)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines()[-4:], ["canvas", "--project", str(directory), "--pencil"])
            self.assertEqual(run(root / "missing").returncode, 2)
            self.assertEqual(run(root, root).returncode, 2)

    def test_dual_demo_uses_only_the_selected_avd_and_bundled_launcher(self):
        launcher = LAUNCH.with_name("AppLoop Mobile Lab.command")
        with tempfile.TemporaryDirectory(prefix="双端 Studio ") as temp:
            root = Path(temp)
            command = root / launcher.name
            shutil.copy2(launcher, command)
            (root / "scripts").mkdir()
            stub = root / "scripts/apploop"
            stub.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
            stub.chmod(0o700)
            for supplied, avd in (([], "AppLoop_API_35"), (["Studio_Test"], "Studio_Test")):
                result = subprocess.run([command, *supplied], cwd=root.parent, capture_output=True,
                                        text=True, timeout=5, check=True)
                self.assertEqual(result.stdout.splitlines()[-3:], ["canvas", "--mobile-demo", avd])
            result = subprocess.run([command, "one", "two"], capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 2)
