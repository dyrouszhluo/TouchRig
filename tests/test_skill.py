from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_SCRIPT = REPO_ROOT / "tools" / "package_skill.py"
SKILL_SRC = REPO_ROOT / "skills" / "apploop"


def _write_executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _make_fake_repo(root: Path) -> None:
    # Copy real skills/apploop into fake repo.
    for src in SKILL_SRC.rglob("*"):
        rel = src.relative_to(REPO_ROOT)
        dst = root / rel
        if src.is_dir():
            dst.mkdir(parents=True, exist_ok=True)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())
            dst.chmod(src.stat().st_mode)

    (root / "LICENSE").write_bytes((REPO_ROOT / "LICENSE").read_bytes())

    # Required runtime directories.
    (root / "apploop").mkdir(parents=True, exist_ok=True)
    (root / "apploop" / "core.py").write_text("# core\n", encoding="utf-8")
    (root / "apploop" / "__pycache__").mkdir()
    (root / "apploop" / "__pycache__" / "core.cpython-311.pyc").write_bytes(b"pyc")

    _write_executable(
        root / "bin" / "apploop",
        "#!/usr/bin/env sh\necho \"BIN:$0:$*\"\n",
    )

    (root / "providers" / "ios-ui").mkdir(parents=True, exist_ok=True)
    _write_executable(
        root / "providers" / "ios-ui" / "build.sh",
        "#!/usr/bin/env sh\necho build\n",
    )
    (root / "providers" / "ios-ui" / ".build").mkdir()
    (root / "providers" / "ios-ui" / ".build" / "artifact.o").write_bytes(b"obj")

    (root / "examples" / "scan-login").mkdir(parents=True, exist_ok=True)
    (root / "examples" / "scan-login" / "DerivedData").mkdir()
    (root / "examples" / "scan-login" / "DerivedData" / "cache").write_text("x", encoding="utf-8")
    (root / "examples" / "scan-login" / "xcuserdata").mkdir()
    (root / "examples" / "scan-login" / "xcuserdata" / "u.plist").write_text("x", encoding="utf-8")
    (root / "examples" / "scan-login" / "App.swift").write_text("// swift\n", encoding="utf-8")
    (root / "examples" / "scan-login" / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (root / "examples" / "scan-login" / "cert.p12").write_bytes(b"cert")
    (root / "examples" / "scan-login" / "credentials.json").write_text("{}\n", encoding="utf-8")
    (root / "examples" / "scan-login" / ".DS_Store").write_bytes(b"ds")

    (root / "labs" / "pencil").mkdir(parents=True, exist_ok=True)
    (root / "labs" / "pencil" / "probe.txt").write_text("ok\n", encoding="utf-8")
    for resource in ("labs/photos", "labs/conditional", "integration/p2", "ci", "studio"):
        directory = root / resource
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "probe.txt").write_text("ok\n", encoding="utf-8")
    for name in ("check_sessions.py", "check_preview.swift"):
        (root / "integration" / "p2" / name).write_text("fixture\n", encoding="utf-8")
    (root / "labs" / "other").mkdir(parents=True, exist_ok=True)
    (root / "labs" / "other" / "skip.txt").write_text("no\n", encoding="utf-8")


class SkillTests(unittest.TestCase):
    def test_skill_files_present_and_executable(self) -> None:
        self.assertTrue((SKILL_SRC / "SKILL.md").is_file())
        self.assertTrue((SKILL_SRC / "agents" / "openai.yaml").is_file())
        self.assertTrue((SKILL_SRC / "references" / "cli-ci-mcp.md").is_file())
        self.assertTrue((SKILL_SRC / "references" / "scenarios.md").is_file())
        self.assertTrue((SKILL_SRC / "references" / "studio.md").is_file())
        launcher = SKILL_SRC / "scripts" / "apploop"
        self.assertTrue(launcher.is_file())
        self.assertTrue(os.access(launcher, os.X_OK))

    def test_launcher_repo_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_repo = Path(tmp) / "repo"
            _make_fake_repo(fake_repo)
            launcher = fake_repo / "skills" / "apploop" / "scripts" / "apploop"
            proc = subprocess.run(
                [str(launcher), "doctor", "--json"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(str((fake_repo / "bin" / "apploop").resolve()), proc.stdout)
            self.assertIn("doctor --json", proc.stdout)

    def test_launcher_missing_binary_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            isolated = Path(tmp) / "apploop" / "scripts"
            isolated.mkdir(parents=True)
            launcher = isolated / "apploop"
            launcher.write_bytes((SKILL_SRC / "scripts" / "apploop").read_bytes())
            launcher.chmod(0o755)
            proc = subprocess.run(
                [str(launcher), "doctor"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("runtime binary not found", proc.stderr)

    def test_package_skill_self_contained_and_filtered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_repo = tmp_path / "repo"
            _make_fake_repo(fake_repo)
            dest = tmp_path / "out" / "apploop"

            proc = subprocess.run(
                [sys.executable, str(PACKAGE_SCRIPT), str(dest), "--repo-root", str(fake_repo)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue((dest / "SKILL.md").is_file())
            self.assertTrue((dest / "agents" / "openai.yaml").is_file())
            self.assertTrue((dest / "references" / "cli-ci-mcp.md").is_file())
            self.assertTrue((dest / "scripts" / "apploop").is_file())
            self.assertTrue(os.access(dest / "scripts" / "apploop", os.X_OK))

            # Included runtime resources.
            self.assertTrue((dest / "runtime" / "apploop" / "core.py").is_file())
            self.assertTrue((dest / "runtime" / "bin" / "apploop").is_file())
            self.assertTrue((dest / "runtime" / "providers" / "ios-ui" / "build.sh").is_file())
            self.assertTrue((dest / "runtime" / "examples" / "scan-login" / "App.swift").is_file())
            self.assertTrue((dest / "runtime" / "labs" / "pencil" / "probe.txt").is_file())

            for resource in ("labs/photos", "labs/conditional", "integration/p2", "ci", "studio"):
                self.assertTrue((dest / "runtime" / resource / "probe.txt").is_file())
            for name in ("check_sessions.py", "check_preview.swift"):
                self.assertTrue((dest / "runtime" / "integration" / "p2" / name).is_file())

            # Excluded directories & files.
            self.assertFalse((dest / "runtime" / "labs" / "other").exists())
            self.assertFalse((dest / "runtime" / "apploop" / "__pycache__").exists())
            self.assertFalse((dest / "runtime" / "providers" / "ios-ui" / ".build").exists())
            self.assertFalse((dest / "runtime" / "examples" / "scan-login" / "DerivedData").exists())
            self.assertFalse((dest / "runtime" / "examples" / "scan-login" / "xcuserdata").exists())
            self.assertFalse((dest / "runtime" / "examples" / "scan-login" / ".env").exists())
            self.assertFalse((dest / "runtime" / "examples" / "scan-login" / "cert.p12").exists())
            self.assertFalse(
                (dest / "runtime" / "examples" / "scan-login" / "credentials.json").exists()
            )
            self.assertFalse((dest / "runtime" / "examples" / "scan-login" / ".DS_Store").exists())

            # Packaged launcher executes bundled runtime/bin/apploop.
            run_proc = subprocess.run(
                [str(dest / "scripts" / "apploop"), "describe", "--json"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(run_proc.returncode, 0, run_proc.stderr)
            self.assertIn(str((dest / "runtime" / "bin" / "apploop").resolve()), run_proc.stdout)
            self.assertIn("describe --json", run_proc.stdout)

    def test_real_package_relocates_and_installs(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = root / "original" / "apploop"
            proc = subprocess.run([sys.executable, str(PACKAGE_SCRIPT), str(dest)],
                                  capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            moved = root / "relocated" / "apploop"
            moved.parent.mkdir()
            dest.rename(moved)
            self.assertEqual((moved / "LICENSE").read_bytes(), (REPO_ROOT / "LICENSE").read_bytes())
            # Simulate local residue in a distributed copy before installation.
            for name in (".gradle", ".kotlin", ".idea", "Demo.xcarchive"):
                (moved / name).mkdir()
                (moved / name / "private").write_text("private")
            for name in ("local.properties", "signing.jks", "app.apk", "app.aab", "app.ipa", ".env"):
                (moved / name).write_text("private")
            (moved / "link").symlink_to(root)
            launcher = moved / "scripts" / "apploop"

            def run(*args):
                result = subprocess.run([str(launcher), "--json", *args], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                return json.loads(result.stdout)

            installed = root / "installed"
            run("setup", "--target", "directory", "--destination", str(installed), "--apply")
            skill = installed / "apploop"
            for name in (".gradle", ".kotlin", ".idea", "Demo.xcarchive", "local.properties",
                         "signing.jks", "app.apk", "app.aab", "app.ipa", ".env", "link"):
                self.assertFalse((skill / name).exists(), name)
            config = run("setup", "--target", "mcp", "--destination", str(skill), "--profile", "all")
            self.assertEqual(config["mcpConfig"]["mcpServers"]["apploop"]["args"][-2:], ["--profile", "all"])
            check = subprocess.run([str(skill / "scripts" / "apploop"), "--json", "describe"],
                                   capture_output=True, text=True)
            self.assertEqual(check.returncode, 0, check.stderr)
            run("setup", "--target", "directory", "--destination", str(installed), "--upgrade", "--apply")

    def test_package_skill_rejects_existing_or_wrong_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_repo = tmp_path / "repo"
            _make_fake_repo(fake_repo)

            wrong_name = tmp_path / "other"
            p1 = subprocess.run(
                [sys.executable, str(PACKAGE_SCRIPT), str(wrong_name), "--repo-root", str(fake_repo)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p1.returncode, 2)

            existing = tmp_path / "apploop"
            existing.mkdir()
            p2 = subprocess.run(
                [sys.executable, str(PACKAGE_SCRIPT), str(existing), "--repo-root", str(fake_repo)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p2.returncode, 2)

    def test_packager_skips_symlinks_and_rejects_nested_destinations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_repo = root / "repo"
            _make_fake_repo(fake_repo)
            external = root / "external"
            external.mkdir()
            (external / "private.txt").write_text("private", encoding="utf-8")
            examples = fake_repo / "examples"
            (examples / "external").symlink_to(external, target_is_directory=True)
            (examples / "internal").symlink_to("scan-login/App.swift")
            (examples / "cycle").symlink_to(".", target_is_directory=True)

            def package(dest):
                return subprocess.run(
                    [sys.executable, str(PACKAGE_SCRIPT), str(dest), "--repo-root", str(fake_repo)],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )

            for source in (examples, fake_repo / "skills" / "apploop"):
                nested = source / "new" / "apploop"
                self.assertEqual(package(nested).returncode, 2)
                self.assertFalse(nested.parent.exists())

            dest = root / "out" / "apploop"
            packaged = package(dest)
            self.assertEqual(packaged.returncode, 0, packaged.stderr)
            for link in ("external", "internal", "cycle"):
                self.assertFalse((dest / "runtime" / "examples" / link).is_symlink())

            bad_dest = root / "apploop"
            outside_dest = root / "never-created" / "apploop"
            bad_dest.symlink_to(outside_dest, target_is_directory=True)
            self.assertEqual(package(bad_dest).returncode, 2)
            self.assertTrue(bad_dest.is_symlink())
            self.assertFalse(outside_dest.parent.exists())

            (dest / "sentinel").write_text("keep", encoding="utf-8")
            self.assertEqual(package(dest).returncode, 2)
            self.assertEqual((dest / "sentinel").read_text(encoding="utf-8"), "keep")


if __name__ == "__main__":
    unittest.main()
