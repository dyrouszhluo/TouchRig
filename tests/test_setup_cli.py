from __future__ import annotations

import argparse
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from apploop import setup_cli

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_SCRIPT = REPO_ROOT / "tools" / "package_skill.py"
SKILL_SRC = REPO_ROOT / "skills" / "apploop"


def _write_executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _make_fake_source_repo(root: Path, marker: str = "v1") -> Path:
    """Create a minimal fake AppLoop source repository with real package_skill.py."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "LICENSE").write_bytes((REPO_ROOT / "LICENSE").read_bytes())
    # Copy real tools/package_skill.py
    (root / "tools").mkdir(parents=True, exist_ok=True)
    shutil.copy2(PACKAGE_SCRIPT, root / "tools" / "package_skill.py")

    # Copy real skills/apploop
    for src in SKILL_SRC.rglob("*"):
        rel = src.relative_to(REPO_ROOT)
        dst = root / rel
        if src.is_dir():
            dst.mkdir(parents=True, exist_ok=True)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())
            dst.chmod(src.stat().st_mode)

    # Required runtime directories
    (root / "apploop").mkdir(parents=True, exist_ok=True)
    (root / "apploop" / "setup_cli.py").write_text(f"# marker={marker}\n", encoding="utf-8")
    (root / "apploop" / "__pycache__").mkdir()
    (root / "apploop" / "__pycache__" / "setup_cli.cpython-39.pyc").write_bytes(b"pyc")

    _write_executable(root / "bin" / "apploop", "#!/usr/bin/env sh\necho ok\n")

    for resource in (
        "studio",
        "providers",
        "examples",
        "labs/pencil",
        "labs/photos",
        "labs/conditional",
        "integration/p2",
        "ci",
    ):
        d = root / resource
        d.mkdir(parents=True, exist_ok=True)
        (d / "probe.txt").write_text(f"{marker}\n", encoding="utf-8")

    # Excluded files & symlinks
    (root / "examples" / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (root / "examples" / "credentials.json").write_text("{}\n", encoding="utf-8")
    (root / "examples" / "cert.p12").write_bytes(b"cert")
    (root / "examples" / "DerivedData").mkdir()
    (root / "examples" / "DerivedData" / "cache.txt").write_text("x", encoding="utf-8")
    os.symlink(root / "examples" / "probe.txt", root / "examples" / "link.txt")

    return root / "apploop" / "setup_cli.py"


def _parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="apploop")
    sub = parser.add_subparsers(dest="cmd")
    setup_cli.add_parser(sub)
    return parser.parse_args(argv)


class SetupCliTests(unittest.TestCase):
    def test_add_parser_options(self) -> None:
        args = _parse(["setup", "--target", "codex", "--destination", "/tmp/test", "--apply"])
        self.assertEqual(args.cmd, "setup")
        self.assertEqual(args.target, "codex")
        self.assertEqual(args.destination, "/tmp/test")
        self.assertTrue(args.apply)
        self.assertFalse(args.remove)
        self.assertFalse(args.upgrade)

    def test_dry_run_does_not_modify_filesystem(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_mod = _make_fake_source_repo(tmp_path / "repo")
            dest = tmp_path / "dest root"
            args = _parse(["setup", "--target", "directory", "--destination", str(dest)])
            res = setup_cli.run(args, tmp_path / "proj", module_file=fake_mod)
            self.assertEqual(res["exitCode"], 0)
            self.assertTrue(res["ok"])
            self.assertTrue(res["dryRun"])
            self.assertFalse(res["applied"])
            self.assertEqual(res["mode"], "source")
            self.assertGreater(res["fileCount"], 0)
            self.assertFalse(dest.exists())

    def test_source_mode_install_and_exclusions_with_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_mod = _make_fake_source_repo(tmp_path / "source repo")
            dest = tmp_path / "install with spaces"
            args = _parse(["setup", "--target", "codex", "--destination", str(dest), "--apply"])
            res = setup_cli.run(args, tmp_path / "my project", module_file=fake_mod)
            self.assertEqual(res["exitCode"], 0, res)
            self.assertTrue(res["applied"])
            self.assertEqual(res["mode"], "source")

            installed = dest / "apploop"
            self.assertTrue((installed / "SKILL.md").is_file())
            self.assertTrue((installed / "scripts" / "apploop").is_file())
            self.assertTrue(os.access(installed / "scripts" / "apploop", os.X_OK))
            self.assertTrue((installed / setup_cli.MANIFEST_NAME).is_file())

            # Excluded items must not exist
            self.assertFalse((installed / "runtime" / "apploop" / "__pycache__").exists())
            self.assertFalse((installed / "runtime" / "examples" / ".env").exists())
            self.assertFalse((installed / "runtime" / "examples" / "credentials.json").exists())
            self.assertFalse((installed / "runtime" / "examples" / "cert.p12").exists())
            self.assertFalse((installed / "runtime" / "examples" / "DerivedData").exists())
            self.assertFalse((installed / "runtime" / "examples" / "link.txt").exists())

            manifest = json.loads((installed / setup_cli.MANIFEST_NAME).read_text(encoding="utf-8"))
            self.assertEqual(manifest["schemaVersion"], 1)
            self.assertEqual(manifest["skillName"], "apploop")
            self.assertIn("scripts/apploop", manifest["files"])

    def test_packaged_mode_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_mod = _make_fake_source_repo(tmp_path / "repo")
            pkg_root = tmp_path / "packaged"
            args1 = _parse(["setup", "--target", "directory", "--destination", str(pkg_root), "--apply"])
            res1 = setup_cli.run(args1, tmp_path / "proj", module_file=fake_mod)
            self.assertEqual(res1["exitCode"], 0)

            packaged_skill = pkg_root / "apploop"
            # Add a cache file and symlink inside packaged_skill to verify filtering in packaged mode
            (packaged_skill / "runtime" / "apploop" / "__pycache__").mkdir()
            (packaged_skill / "runtime" / "apploop" / "__pycache__" / "x.pyc").write_bytes(b"pyc")
            (packaged_skill / "secret.key").write_text("nope", encoding="utf-8")
            os.symlink(packaged_skill / "SKILL.md", packaged_skill / "SKILL.link")

            packaged_mod = packaged_skill / "runtime" / "apploop" / "setup_cli.py"
            dest2 = tmp_path / "claude-test"
            args2 = _parse(["setup", "--target", "claude", "--destination", str(dest2), "--apply"])
            res2 = setup_cli.run(args2, tmp_path / "proj", module_file=packaged_mod)
            self.assertEqual(res2["exitCode"], 0, res2)
            self.assertEqual(res2["mode"], "packaged")

            installed2 = dest2 / "apploop"
            self.assertTrue((installed2 / "scripts" / "apploop").is_file())
            self.assertTrue((installed2 / "runtime" / "apploop" / "setup_cli.py").is_file())
            self.assertFalse((installed2 / "runtime" / "apploop" / "__pycache__").exists())
            self.assertFalse((installed2 / "secret.key").exists())
            self.assertFalse((installed2 / "SKILL.link").exists())

    def test_refuses_unmanaged_overwrite_and_manual_edits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_mod = _make_fake_source_repo(tmp_path / "repo")
            unmanaged = tmp_path / "existing" / "apploop"
            unmanaged.mkdir(parents=True)
            (unmanaged / "custom.txt").write_text("user data\n", encoding="utf-8")

            # Fresh install refuses unmanaged directory
            args = _parse(["setup", "--target", "directory", "--destination", str(tmp_path / "existing"), "--apply"])
            res = setup_cli.run(args, tmp_path / "proj", module_file=fake_mod)
            self.assertEqual(res["exitCode"], setup_cli.EXIT_CONFIG)
            self.assertEqual(res["error"]["code"], "UNMANAGED_DESTINATION")
            self.assertNotIn(str(tmp_path), res["error"]["message"])

            # Upgrade refuses unmanaged directory
            args_up = _parse([
                "setup", "--target", "directory", "--destination", str(tmp_path / "existing"), "--upgrade", "--apply"
            ])
            res_up = setup_cli.run(args_up, tmp_path / "proj", module_file=fake_mod)
            self.assertEqual(res_up["exitCode"], setup_cli.EXIT_CONFIG)
            self.assertEqual(res_up["error"]["code"], "UNMANAGED_DESTINATION")

    def test_upgrade_guarded_and_atomic_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_mod_v1 = _make_fake_source_repo(tmp_path / "repo_v1", marker="v1")
            fake_mod_v2 = _make_fake_source_repo(tmp_path / "repo_v2", marker="v2")
            dest = tmp_path / "skills"

            # Install v1
            res1 = setup_cli.run(
                _parse(["setup", "--target", "directory", "--destination", str(dest), "--apply"]),
                tmp_path / "proj",
                module_file=fake_mod_v1,
            )
            self.assertEqual(res1["exitCode"], 0)
            v1_version = res1["version"]

            # Modify an owned file -> upgrade must refuse
            skill_md = dest / "apploop" / "SKILL.md"
            original_md = skill_md.read_bytes()
            skill_md.write_text("manual edit\n", encoding="utf-8")
            res_blocked = setup_cli.run(
                _parse(["setup", "--target", "directory", "--destination", str(dest), "--upgrade", "--apply"]),
                tmp_path / "proj",
                module_file=fake_mod_v2,
            )
            self.assertEqual(res_blocked["exitCode"], setup_cli.EXIT_CONFIG)
            self.assertEqual(res_blocked["error"]["code"], "MANUAL_EDITS_DETECTED")
            self.assertIn("SKILL.md", res_blocked["modified"])

            # Restore owned file, add unmanaged file -> upgrade must refuse
            skill_md.write_bytes(original_md)
            extra = dest / "apploop" / "notes.txt"
            extra.write_text("keep me\n", encoding="utf-8")
            res_unmanaged = setup_cli.run(
                _parse(["setup", "--target", "directory", "--destination", str(dest), "--upgrade", "--apply"]),
                tmp_path / "proj",
                module_file=fake_mod_v2,
            )
            self.assertEqual(res_unmanaged["exitCode"], setup_cli.EXIT_CONFIG)
            self.assertEqual(res_unmanaged["error"]["code"], "UNMANAGED_FILES_PRESENT")
            extra.unlink()

            # Simulate failure on second rename -> rollback must preserve v1
            calls = {"n": 0}

            def failing_rename(src: Path, dst: Path) -> None:
                calls["n"] += 1
                if calls["n"] == 2:
                    raise OSError("simulated rename failure")
                os.rename(src, dst)

            res_fail = setup_cli.run(
                _parse(["setup", "--target", "directory", "--destination", str(dest), "--upgrade", "--apply"]),
                tmp_path / "proj",
                module_file=fake_mod_v2,
                rename_fn=failing_rename,
            )
            self.assertEqual(res_fail["exitCode"], setup_cli.EXIT_EXECUTION)
            self.assertNotIn(str(tmp_path), res_fail["error"]["message"])
            self.assertEqual(
                (dest / "apploop" / "runtime" / "ci" / "probe.txt").read_text(encoding="utf-8"),
                "v1\n",
            )

            # Clean upgrade to v2 succeeds
            res_ok = setup_cli.run(
                _parse(["setup", "--target", "directory", "--destination", str(dest), "--upgrade", "--apply"]),
                tmp_path / "proj",
                module_file=fake_mod_v2,
            )
            self.assertEqual(res_ok["exitCode"], 0, res_ok)
            self.assertEqual(res_ok["previousVersion"], v1_version)
            self.assertNotEqual(res_ok["version"], v1_version)
            self.assertEqual(
                (dest / "apploop" / "runtime" / "ci" / "probe.txt").read_text(encoding="utf-8"),
                "v2\n",
            )

    def test_remove_owned_only_and_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_mod = _make_fake_source_repo(tmp_path / "repo")
            dest = tmp_path / "skills"

            setup_cli.run(
                _parse(["setup", "--target", "directory", "--destination", str(dest), "--apply"]),
                tmp_path / "proj",
                module_file=fake_mod,
            )

            # Add an unmanaged file and edit one owned file
            unmanaged = dest / "apploop" / "user-note.txt"
            unmanaged.write_text("do not delete\n", encoding="utf-8")
            edited = dest / "apploop" / "SKILL.md"
            edited.write_text("my edits\n", encoding="utf-8")

            # Dry-run remove
            res_dry = setup_cli.run(
                _parse(["setup", "--target", "directory", "--destination", str(dest), "--remove"]),
                tmp_path / "proj",
                module_file=fake_mod,
            )
            self.assertEqual(res_dry["exitCode"], 0)
            self.assertTrue(res_dry["dryRun"])
            self.assertIn("scripts/apploop", res_dry["wouldRemove"])
            self.assertIn("SKILL.md", res_dry["wouldPreserve"])
            self.assertIn("user-note.txt", res_dry["wouldPreserve"])
            self.assertTrue((dest / "apploop" / "scripts" / "apploop").is_file())

            # Apply remove: owned unmodified files removed, edited & unmanaged preserved
            res_rm = setup_cli.run(
                _parse(["setup", "--target", "directory", "--destination", str(dest), "--remove", "--apply"]),
                tmp_path / "proj",
                module_file=fake_mod,
            )
            self.assertEqual(res_rm["exitCode"], 0)
            self.assertTrue(res_rm["applied"])
            self.assertFalse((dest / "apploop" / "scripts" / "apploop").exists())
            self.assertTrue(unmanaged.is_file())
            self.assertTrue(edited.is_file())

    def test_path_safety_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_mod = _make_fake_source_repo(tmp_path / "repo")

            # Parent traversal
            res_trav = setup_cli.run(
                _parse(["setup", "--target", "directory", "--destination", str(tmp_path / "a" / ".." / "b")]),
                tmp_path / "proj",
                module_file=fake_mod,
            )
            self.assertEqual(res_trav["exitCode"], setup_cli.EXIT_CONFIG)
            self.assertEqual(res_trav["error"]["code"], "INVALID_DESTINATION")
            self.assertNotIn(str(tmp_path), res_trav["error"]["message"])

            # Symlink destination
            real_dir = tmp_path / "real"
            real_dir.mkdir()
            link_dir = tmp_path / "link"
            os.symlink(real_dir, link_dir)
            res_sym = setup_cli.run(
                _parse(["setup", "--target", "directory", "--destination", str(link_dir)]),
                tmp_path / "proj",
                module_file=fake_mod,
            )
            self.assertEqual(res_sym["exitCode"], setup_cli.EXIT_CONFIG)
            self.assertEqual(res_sym["error"]["code"], "SYMLINK_REJECTED")

            # Destination inside source
            inside = tmp_path / "repo" / "nested"
            res_in = setup_cli.run(
                _parse(["setup", "--target", "directory", "--destination", str(inside)]),
                tmp_path / "proj",
                module_file=fake_mod,
            )
            self.assertEqual(res_in["exitCode"], setup_cli.EXIT_CONFIG)
            self.assertEqual(res_in["error"]["code"], "DESTINATION_INSIDE_SOURCE")

    def test_mcp_target_prints_config_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_mod = _make_fake_source_repo(tmp_path / "repo")
            project = tmp_path / "my app"
            project.mkdir()

            # Fallback to source launcher when no installed roots exist
            res1 = setup_cli.run(
                _parse(["setup", "--target", "mcp", "--apply"]),
                project,
                module_file=fake_mod,
                mcp_default_roots=[],
            )
            self.assertEqual(res1["exitCode"], 0)
            self.assertTrue(res1["readOnly"])
            self.assertFalse(res1["applied"])
            cfg1 = res1["mcpConfig"]["mcpServers"]["apploop"]
            self.assertEqual(cfg1["command"], str((tmp_path / "repo" / "bin" / "apploop").resolve()))
            self.assertEqual(cfg1["args"], ["--project", str(project.resolve()), "mcp", "serve"])

            # With explicit installed destination
            dest = tmp_path / "installed"
            setup_cli.run(
                _parse(["setup", "--target", "directory", "--destination", str(dest), "--apply"]),
                project,
                module_file=fake_mod,
            )
            res2 = setup_cli.run(
                _parse(["setup", "--target", "mcp", "--destination", str(dest)]),
                project,
                module_file=fake_mod,
                mcp_default_roots=[],
            )
            self.assertEqual(res2["exitCode"], 0)
            self.assertEqual(res2["launcherSource"], "destination")
            cfg2 = res2["mcpConfig"]["mcpServers"]["apploop"]
            self.assertEqual(cfg2["command"], str((dest / "apploop" / "scripts" / "apploop").resolve()))


if __name__ == "__main__":
    unittest.main()
