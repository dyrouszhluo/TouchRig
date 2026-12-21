from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class InputsEntryTests(unittest.TestCase):
    def test_entry_forwards_only_checker_and_exit_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = Path(tmp)
            python = fake_bin / "python3"
            python.write_text(
                '#!/bin/sh\n[ "$#" -eq 1 ] || exit 99\n'
                '[ "$1" = "$EXPECTED_CHECKER" ] || exit 98\n'
                'printf "{\\"outcome\\":\\"mock\\"}\\n"\nexit "$MOCK_EXIT"\n',
                encoding="utf-8",
            )
            python.chmod(0o755)
            env = {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}", "MOCK_EXIT": "17",
                   "EXPECTED_CHECKER": str(ROOT / "integration/p2/check_sessions.py")}
            proc = subprocess.run([str(ROOT / "ci/check-inputs.sh")], env=env,
                                  capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 17)
            self.assertEqual(json.loads(proc.stdout), {"outcome": "mock"})
            for arg in ("--allow-device", "--help", "unexpected"):
                rejected = subprocess.run([str(ROOT / "ci/check-inputs.sh"), arg], env=env,
                                          capture_output=True, text=True, check=False)
                self.assertEqual(rejected.returncode, 2)
                self.assertEqual(rejected.stdout, "")
                self.assertIn("Usage:", rejected.stderr)


if __name__ == "__main__":
    unittest.main()
