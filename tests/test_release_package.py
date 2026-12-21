"""Offline release integration checks using an isolated Git worktree."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]


def run(*args, cwd=None):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True)


def git(root, *args):
    p = run("git", "-C", str(root), *args)
    if p.returncode:
        raise AssertionError(p.stderr)
    return p.stdout.strip()


class ReleaseTests(unittest.TestCase):
    def test_release_from_worktree(self):
        if not shutil.which("git"):
            self.skipTest("Git unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            repo.mkdir()
            # Copy the source inputs so this also works in a Git-free archive.
            dirs = ("apploop", "bin", "studio", "providers", "examples", "labs",
                    "integration", "ci", "skills", "tools", "tests", "docs")
            ignore = shutil.ignore_patterns(".git", "__pycache__", ".build", "build", ".gradle", ".kotlin", ".swiftpm", "xcuserdata",
                                            "*.pyc", ".DS_Store")
            for name in dirs:
                shutil.copytree(ROOT / name, repo / name, ignore=ignore)
            shutil.copy2(ROOT / "LICENSE", repo / "LICENSE")
            git(repo, "init", "-q")
            git(repo, "add", ".")
            git(repo, "-c", "user.name=Release Test", "-c", "user.email=test@example.invalid",
                "commit", "-qm", "fixture")
            worktree = base / "worktree"
            git(repo, "worktree", "add", "--detach", str(worktree), "HEAD")
            (worktree / "untracked.txt").write_text("excluded")
            script = worktree / "tools/package_release.py"

            def package(dest):
                return run(sys.executable, "-B", str(script), str(dest))

            first, second = base / "first", base / "second"
            p = package(first)
            self.assertEqual(p.returncode, 0, p.stderr)
            p = package(second)
            self.assertEqual(p.returncode, 0, p.stderr)
            for name in ("apploop-source.zip", "apploop-skill.zip", "release.json", "SHA256SUMS"):
                self.assertEqual((first / name).read_bytes(), (second / name).read_bytes())
            manifest = json.loads((first / "release.json").read_text())
            self.assertEqual(manifest["commit"], git(repo, "rev-parse", "HEAD"))
            self.assertNotIn("untracked.txt", manifest["source_files"])
            for name, info in manifest["archives"].items():
                data = (first / name).read_bytes()
                self.assertEqual(hashlib.sha256(data).hexdigest(), info["sha256"])
                self.assertEqual(len(data), info["size"])
            with zipfile.ZipFile(first / "apploop-source.zip") as archive:
                self.assertIn("apploop-source/LICENSE", archive.namelist())
            with zipfile.ZipFile(first / "apploop-skill.zip") as archive:
                self.assertIn("apploop/LICENSE", archive.namelist())
            relocated = base / "relocated"
            (first / "apploop").rename(relocated)
            for guide in relocated.rglob("*.md"):
                for target in re.findall(r"\]\(([^)]+)\)", guide.read_text(encoding="utf-8")):
                    local = target.split("#", 1)[0]
                    if local and "://" not in local and not local.startswith("mailto:"):
                        dest = (guide.parent / local).resolve()
                        self.assertTrue(dest.is_relative_to(relocated.resolve()) and dest.exists(),
                                        f"{guide.name} links outside the package or to a missing file: {local}")
            p = run(str(relocated / "scripts/apploop"), "--json", "describe")
            self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
            (first / "sentinel").write_text("keep")
            self.assertNotEqual(package(first).returncode, 0)
            self.assertEqual((first / "sentinel").read_text(), "keep")
            excluded = worktree / "demo/.gradle/local.bin"
            excluded.parent.mkdir(parents=True)
            excluded.write_bytes(b"private cache")
            git(worktree, "add", "-f", str(excluded))
            git(worktree, "-c", "user.name=Release Test", "-c", "user.email=test@example.invalid",
                "commit", "-qm", "simulate accidental cache check-in")
            blocked = base / "blocked"
            self.assertIn("excluded file", package(blocked).stderr)
            self.assertFalse(blocked.exists())
            (worktree / "LICENSE").write_text("modified")
            failed = base / "failed"
            self.assertIn("dirty", package(failed).stderr)
            self.assertFalse(failed.exists())


if __name__ == "__main__":
    unittest.main()
