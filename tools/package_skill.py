#!/usr/bin/env python3
"""Package skills/apploop into a self-contained skill directory.

Usage:
    python3 tools/package_skill.py /tmp/demo/apploop [--repo-root /path/to/repo]
"""

from __future__ import annotations

import argparse
import shutil
import stat
import sys
from pathlib import Path

# Allow direct execution from any working directory.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apploop.package_files import _copy_filtered_tree

SKILL_NAME = "apploop"

RUNTIME_ITEMS = (
    ("apploop", "apploop"),
    ("bin", "bin"),
    ("studio", "studio"),
    ("providers", "providers"),
    ("examples", "examples"),
    ("labs/pencil", "labs/pencil"),
    ("labs/photos", "labs/photos"),
    ("labs/conditional", "labs/conditional"),
    ("integration/p2", "integration/p2"),
    ("ci", "ci"),
)


def package_skill(dest: Path, repo_root: Path) -> Path:
    repo_root = repo_root.resolve()
    if dest.name != SKILL_NAME:
        raise ValueError(f"destination directory must be named '{SKILL_NAME}', got '{dest.name}'")
    dest = dest.parent.resolve() / dest.name
    if dest.is_symlink() or dest.exists():
        raise FileExistsError(f"destination directory already exists: {dest}")

    skill_src = repo_root / "skills" / SKILL_NAME
    # Integration helpers are used by CI and runtime commands. Some are
    # platform specific and may be absent from older source distributions.
    optional_items = (
        "docs", "integration/p1", "integration/mobile", "integration/studio", "integration/delivery",
        "integration/android-jvm", "integration/capture-kit", "integration/debugger", "integration/android-diagnostics",
        "integration/mac_runner", "integration/pencil-only", "integration/pencil-native",
        "tools/delivery-adapters",
    )
    items = RUNTIME_ITEMS + tuple(
        (rel, rel) for rel in optional_items if (repo_root / rel).exists()
    )
    sources = [skill_src] + [repo_root / rel_src for rel_src, _ in items]
    license_file = repo_root / "LICENSE"
    if license_file.is_symlink() or not license_file.is_file():
        raise ValueError(f"expected a real license file: {license_file}")
    for source in sources:
        if source.resolve() != source or not source.is_dir():
            raise ValueError(f"expected a real source directory: {source}")
        if dest.is_relative_to(source):
            raise ValueError(f"destination would be inside a source directory: {source}")

    # Claim the destination before copying so another packager's output cannot
    # be merged with or removed by this one.
    dest.mkdir(parents=True, exist_ok=False)
    try:
        _copy_filtered_tree(skill_src, dest)
        shutil.copy2(license_file, dest / "LICENSE")

        runtime_root = dest / "runtime"
        runtime_root.mkdir()
        for rel_src, rel_dst in items:
            target = runtime_root / rel_dst
            target.mkdir(parents=True)
            _copy_filtered_tree(repo_root / rel_src, target)

        # In the portable layout, the Skill entry and license are one
        # directory above runtime. Keep the offline documentation navigable.
        for guide in (runtime_root / "docs").glob("*.md"):
            content = guide.read_text(encoding="utf-8")
            relocated = (content.replace("](../skills/apploop/", "](../../")
                         .replace("](../LICENSE)", "](../../LICENSE)")
                         .replace("](../README.md)", "](../../SKILL.md)"))
            if relocated != content:
                guide.write_text(relocated, encoding="utf-8")

        # The optional PTY smoke runner imports its isolated sandbox fixture.
        if (runtime_root / "integration/delivery/cli_smoke.py").is_file():
            fixture = repo_root / "tests/test_delivery.py"
            if fixture.resolve() != fixture or not fixture.is_file():
                raise ValueError("missing regular delivery sandbox fixture")
            (runtime_root / "tests").mkdir()
            shutil.copy2(fixture, runtime_root / "tests/test_delivery.py")

        launcher = dest / "scripts" / SKILL_NAME
        runtime_bin = runtime_root / "bin" / SKILL_NAME
        if not launcher.is_file() or not runtime_bin.is_file():
            raise FileNotFoundError("missing skill launcher or runtime binary")
        mode = launcher.stat().st_mode
        launcher.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise

    return dest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build a self-contained apploop skill directory."
    )
    parser.add_argument(
        "dest",
        help="Path to NEW target directory named 'apploop' (e.g. /tmp/demo/apploop)",
    )
    parser.add_argument(
        "--repo-root",
        default=str(Path(__file__).resolve().parents[1]),
        help="Source repository root (default: inferred from script location)",
    )
    args = parser.parse_args(argv)

    try:
        out = package_skill(Path(args.dest), Path(args.repo_root))
    except Exception as exc:
        print(f"package_skill: {exc}", file=sys.stderr)
        return 2

    print(str(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
