#!/usr/bin/env python3
"""Build an offline release from the clean tracked HEAD of this Git worktree.

Usage: python3 -B tools/package_release.py NEW_DIRECTORY
The destination must not exist. Git and Python 3.9+ are required.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from apploop.package_files import _is_excluded_name


def git(root: Path, *args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(["git", "-C", str(root), *args], input=data,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          check=True).stdout


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def json_bytes(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, indent=2) + "\n").encode()


def snapshot(root: Path, dest: Path) -> str:
    top = Path(os.fsdecode(git(root, "rev-parse", "--show-toplevel").rstrip(b"\n")))
    if top.resolve() != root.resolve():
        raise ValueError("script must be in the Git worktree root")
    if git(root, "status", "--porcelain=v1", "--untracked-files=no"):
        raise ValueError("tracked worktree or index is dirty")
    commit = git(root, "rev-parse", "HEAD").decode().strip()
    entries = git(root, "ls-tree", "-rz", "--full-tree", commit).split(b"\0")
    records = []
    for entry in filter(None, entries):
        meta, raw = entry.split(b"\t", 1)
        mode, kind, oid = meta.decode().split()
        name = raw.decode("utf-8")
        path = PurePosixPath(name)
        if (mode not in ("100644", "100755") or kind != "blob"
                or path.is_absolute() or any(p in (".", "..", ".git") for p in name.split("/"))
                or "\\" in name or not name or any(not p for p in name.split("/"))):
            raise ValueError(f"unsafe or nonregular tracked entry: {name}")
        if (any(_is_excluded_name(part, True) or _is_excluded_name(part, False)
                for part in path.parts[:-1]) or _is_excluded_name(path.name, False)):
            raise ValueError(f"potential credential or excluded file: {name}")
        records.append((name, mode, oid))
    # Read immutable objects in one Git process; never follow worktree links.
    batch = git(root, "cat-file", "--batch", data="".join(
        oid + "\n" for _, _, oid in records).encode())
    offset = 0
    for name, mode, oid in records:
        end = batch.index(b"\n", offset)
        actual, kind, size = batch[offset:end].decode().split()
        if actual != oid or kind != "blob":
            raise ValueError("unexpected Git object")
        start = end + 1
        content = batch[start:start + int(size)]
        offset = start + int(size) + 1
        if re.search(rb"(?m)^-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----\r?$", content):
            raise ValueError(f"private key material: {name}")
        target = dest / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        target.chmod(0o755 if mode == "100755" else 0o644)
    return commit


def version(root: Path) -> str:
    tree = ast.parse((root / "apploop/__init__.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "__version__" for t in node.targets):
            value = ast.literal_eval(node.value)
            if isinstance(value, str):
                return value
    raise ValueError("missing literal version")


def files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file())


def inventory(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): {
        "sha256": digest(p.read_bytes()), "size": p.stat().st_size,
        "mode": "0755" if p.stat().st_mode & 0o111 else "0644"
    } for p in files(root)}


def zip_tree(root: Path, output: Path, prefix: str) -> None:
    # Stored entries avoid compressor version differences.
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
        for p in files(root):
            info = zipfile.ZipInfo(prefix + "/" + p.relative_to(root).as_posix(),
                                   date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (0o100755 if p.stat().st_mode & 0o111 else 0o100644) << 16
            archive.writestr(info, p.read_bytes())


def build(dest: Path, root: Path = ROOT) -> None:
    # mkdir is the exclusive claim; cleanup applies only after it succeeds.
    dest.mkdir()
    try:
        with tempfile.TemporaryDirectory(prefix="apploop-release-") as tmp:
            stage = Path(tmp) / "source"
            stage.mkdir()
            commit = snapshot(root, stage)
            license_data = (stage / "LICENSE").read_bytes()
            if b"MIT License" not in license_data:
                raise ValueError("expected MIT license")
            subprocess.run([sys.executable, "-B", str(stage / "tools/package_skill.py"),
                            str(dest.resolve() / "apploop")], check=True,
                           stdout=subprocess.PIPE)
            source_files = inventory(stage)
            skill_files = inventory(dest / "apploop")
            zip_tree(stage, dest / "apploop-source.zip", "apploop-source")
            zip_tree(dest / "apploop", dest / "apploop-skill.zip", "apploop")
            archives = {}
            for name in ("apploop-source.zip", "apploop-skill.zip"):
                data = (dest / name).read_bytes()
                archives[name] = {"sha256": digest(data), "size": len(data)}
            manifest = {"version": version(stage), "commit": commit, "archives": archives,
                        "source_files": source_files, "skill_files": skill_files}
            (dest / "release.json").write_bytes(json_bytes(manifest))
            names = sorted([*archives, "release.json"])
            (dest / "SHA256SUMS").write_text("".join(
                f"{digest((dest / name).read_bytes())}  {name}\n" for name in names),
                encoding="utf-8")
    except BaseException:
        shutil.rmtree(dest)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        build(args.destination)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"package_release: {exc}", file=sys.stderr)
        return 2
    print(args.destination.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
