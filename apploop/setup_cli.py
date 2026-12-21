from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import stat
import tempfile
from pathlib import Path, PurePath
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from . import __version__

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_EXECUTION = 4

SKILL_NAME = "apploop"
MANIFEST_NAME = ".apploop-manifest.json"
MANIFEST_SCHEMA_VERSION = 1

TARGETS = ("codex", "claude", "directory", "mcp")

from .package_files import _copy_filtered_tree


def add_parser(subparsers: Any) -> argparse.ArgumentParser:
    from .profiles import PROFILES

    parser = subparsers.add_parser(
        "setup",
        help="Install, upgrade, remove, or print MCP config for the AppLoop skill",
    )
    parser.add_argument(
        "--target",
        choices=list(TARGETS),
        required=True,
        help="Install target (codex, claude, directory) or mcp config output",
    )
    parser.add_argument(
        "--profile", choices=PROFILES, default=None,
        help="Tool profile for --target mcp (default: all)",
    )
    parser.add_argument(
        "--destination",
        default=None,
        help="Target root directory (required for --target directory; optional override for tests)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply filesystem changes (default is dry-run)",
    )
    parser.add_argument(
        "--remove",
        action="store_true",
        help="Remove only owned files tracked by the ownership manifest",
    )
    parser.add_argument(
        "--upgrade",
        action="store_true",
        help="Upgrade an existing managed installation after verifying fingerprints",
    )
    return parser


def _err(code: str, message: str, exit_code: int = EXIT_CONFIG, **extra: Any) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "ok": False,
        "error": {"code": code, "message": message},
        "exitCode": exit_code,
    }
    payload.update(extra)
    return payload


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _hash_tree(root: Path) -> Dict[str, str]:
    files: Dict[str, str] = {}
    for current, dirs, filenames in os.walk(root):
        dirs.sort()
        filenames.sort()
        cur_path = Path(current)
        # Do not descend into symlinks.
        dirs[:] = [d for d in dirs if not (cur_path / d).is_symlink()]
        for name in filenames:
            if name == MANIFEST_NAME and cur_path == root:
                continue
            full = cur_path / name
            if full.is_symlink() or not full.is_file():
                continue
            rel = full.relative_to(root).as_posix()
            files[rel] = _sha256_file(full)
    return files


def _content_digest(files: Dict[str, str]) -> str:
    h = hashlib.sha256()
    for rel in sorted(files):
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(files[rel].encode("ascii"))
        h.update(b"\n")
    return h.hexdigest()


def _build_manifest(files: Dict[str, str], mode: str) -> Dict[str, Any]:
    digest = _content_digest(files)
    return {
        "schemaVersion": MANIFEST_SCHEMA_VERSION,
        "skillName": SKILL_NAME,
        "version": f"{__version__}+{digest[:12]}",
        "contentHash": digest,
        "mode": mode,
        "files": files,
    }


def _detect_source_info(module_file: Optional[Path] = None) -> Tuple[str, Path]:
    """Return (mode, root) where mode is 'source' or 'packaged'."""
    here = (module_file or Path(__file__)).resolve()
    # <repo>/apploop/setup_cli.py -> repo_root = parents[1]
    repo_root = here.parents[1]
    if (repo_root / "tools" / "package_skill.py").is_file() and (repo_root / "skills" / SKILL_NAME).is_dir():
        return "source", repo_root

    # <skill>/runtime/apploop/setup_cli.py -> skill_root = parents[2]
    if len(here.parents) >= 3:
        skill_root = here.parents[2]
        if (skill_root / "scripts" / SKILL_NAME).is_file() and (skill_root / "runtime" / SKILL_NAME).is_dir():
            return "packaged", skill_root

    raise FileNotFoundError("unable to locate AppLoop source repository or packaged skill")


def _load_packager(packager_path: Path) -> Callable[[Path, Path], Path]:
    spec = importlib.util.spec_from_file_location("_apploop_package_skill", str(packager_path))
    if spec is None or spec.loader is None:
        raise RuntimeError("failed to load skill packager module")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fn = getattr(mod, "package_skill", None)
    if not callable(fn):
        raise RuntimeError("skill packager is missing package_skill helper")
    return fn


def _stage_skill(mode: str, source_root: Path, stage_skill_dir: Path) -> Dict[str, Any]:
    if mode == "source":
        packager = _load_packager(source_root / "tools" / "package_skill.py")
        packager(stage_skill_dir, source_root)
    elif mode == "packaged":
        stage_skill_dir.mkdir(parents=True, exist_ok=False)
        _copy_filtered_tree(source_root, stage_skill_dir)
        launcher = stage_skill_dir / "scripts" / SKILL_NAME
        runtime_pkg = stage_skill_dir / "runtime" / SKILL_NAME
        if not launcher.is_file() or not runtime_pkg.is_dir():
            raise FileNotFoundError("packaged skill is missing launcher or runtime")
        launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    else:
        raise ValueError(f"unsupported install mode: {mode}")

    files = _hash_tree(stage_skill_dir)
    manifest = _build_manifest(files, mode)
    manifest_path = stage_skill_dir / MANIFEST_NAME
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def _validate_raw_destination(raw: str) -> Optional[str]:
    if not raw or not raw.strip():
        return "destination path must not be empty"
    if "\x00" in raw:
        return "destination path contains invalid null byte"
    parts = PurePath(raw).parts
    if ".." in parts:
        return "destination path must not contain parent traversal ('..')"
    return None


def _default_target_dir(target: str) -> Path:
    if target == "codex":
        codex_home = os.environ.get("CODEX_HOME")
        base = Path(codex_home) if codex_home else (Path.home() / ".codex")
        return base / "skills" / SKILL_NAME
    if target == "claude":
        claude_home = os.environ.get("CLAUDE_HOME")
        base = Path(claude_home) if claude_home else (Path.home() / ".claude")
        return base / "skills" / SKILL_NAME
    raise ValueError(f"no default destination for target {target!r}")


def _resolve_target_dir(target: str, destination: Optional[str]) -> Tuple[Optional[Path], Optional[Dict[str, Any]]]:
    if target == "directory" and not destination:
        return None, _err("INVALID_ARGS", "--destination is required when --target is directory")

    if destination is not None:
        problem = _validate_raw_destination(destination)
        if problem:
            return None, _err("INVALID_DESTINATION", problem)
        dest_path = Path(destination).expanduser()
        if dest_path.is_symlink():
            return None, _err("SYMLINK_REJECTED", "destination path must not be a symlink")
        if dest_path.name == SKILL_NAME:
            target_dir = dest_path
        else:
            target_dir = dest_path / SKILL_NAME
    else:
        target_dir = _default_target_dir(target)

    if target_dir.is_symlink():
        return None, _err("SYMLINK_REJECTED", "target skill directory must not be a symlink")
    if target_dir.parent.is_symlink():
        # Allow macOS system symlinks like /tmp -> /private/tmp, but reject
        # user-created symlinks when the user explicitly passed a symlinked leaf.
        pass

    return target_dir, None


def _is_inside_source(target_dir: Path, source_root: Path) -> bool:
    src_resolved = source_root.resolve()
    parent_resolved = target_dir.parent.resolve()
    candidate = parent_resolved / target_dir.name
    if candidate == src_resolved or candidate.is_relative_to(src_resolved):
        return True
    return False


def _load_manifest(target_dir: Path) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    manifest_path = target_dir / MANIFEST_NAME
    if manifest_path.is_symlink():
        return None, _err("SYMLINK_REJECTED", "ownership manifest must not be a symlink")
    if not manifest_path.is_file():
        return None, _err(
            "UNMANAGED_DESTINATION",
            "destination exists without a valid AppLoop ownership manifest",
        )
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None, _err("INVALID_MANIFEST", "ownership manifest is unreadable or corrupted")
    if (
        not isinstance(data, dict)
        or data.get("schemaVersion") != MANIFEST_SCHEMA_VERSION
        or data.get("skillName") != SKILL_NAME
        or not isinstance(data.get("files"), dict)
    ):
        return None, _err("INVALID_MANIFEST", "ownership manifest has an invalid structure")
    return data, None


def _inspect_existing(target_dir: Path, manifest: Dict[str, Any]) -> Dict[str, List[str]]:
    owned_files: Dict[str, str] = manifest["files"]
    intact: List[str] = []
    modified: List[str] = []
    missing: List[str] = []
    symlinks: List[str] = []
    unmanaged: List[str] = []

    for rel, expected_hash in sorted(owned_files.items()):
        if not isinstance(rel, str) or not isinstance(expected_hash, str):
            continue
        p = PurePath(rel)
        if p.is_absolute() or ".." in p.parts:
            modified.append(rel)
            continue
        full = target_dir / rel
        # An owned path may have been replaced through a symlinked ancestor.
        # Never read or remove files through that ancestor.
        if any((target_dir / Path(*p.parts[:i])).is_symlink()
               for i in range(1, len(p.parts))):
            symlinks.append(rel)
            continue
        if full.is_symlink():
            symlinks.append(rel)
        elif not full.is_file():
            missing.append(rel)
        elif _sha256_file(full) != expected_hash:
            modified.append(rel)
        else:
            intact.append(rel)

    for current, dirs, filenames in os.walk(target_dir):
        dirs.sort()
        filenames.sort()
        cur_path = Path(current)
        for d in list(dirs):
            dp = cur_path / d
            if dp.is_symlink():
                symlinks.append(dp.relative_to(target_dir).as_posix())
                dirs.remove(d)
        for name in filenames:
            if name == MANIFEST_NAME and cur_path == target_dir:
                continue
            full = cur_path / name
            rel = full.relative_to(target_dir).as_posix()
            if full.is_symlink():
                if rel not in symlinks:
                    symlinks.append(rel)
            elif rel not in owned_files:
                unmanaged.append(rel)

    return {
        "intact": intact,
        "modified": modified,
        "missing": missing,
        "symlinks": symlinks,
        "unmanaged": unmanaged,
    }


def _prune_empty_dirs(root: Path) -> None:
    for current, dirs, filenames in os.walk(root, topdown=False):
        cur_path = Path(current)
        if cur_path.is_symlink():
            continue
        try:
            if not any(cur_path.iterdir()):
                cur_path.rmdir()
        except OSError:
            pass


def _handle_remove(target: str, target_dir: Path, apply: bool) -> Dict[str, Any]:
    if not target_dir.exists():
        return _err("NOT_INSTALLED", "target skill directory is not installed")
    if not target_dir.is_dir():
        return _err("UNMANAGED_DESTINATION", "target path is not a directory")

    manifest, err = _load_manifest(target_dir)
    if err is not None:
        return err
    assert manifest is not None

    audit = _inspect_existing(target_dir, manifest)
    to_remove = list(audit["intact"])
    preserved = sorted(set(audit["modified"] + audit["unmanaged"] + audit["symlinks"]))

    if not apply:
        return {
            "ok": True,
            "action": "remove",
            "target": target,
            "applied": False,
            "dryRun": True,
            "wouldRemove": to_remove,
            "wouldPreserve": preserved,
            "exitCode": EXIT_OK,
        }

    removed: List[str] = []
    for rel in to_remove:
        full = target_dir / rel
        if full.is_symlink() or not full.is_file():
            continue
        full.unlink()
        removed.append(rel)

    manifest_path = target_dir / MANIFEST_NAME
    if not preserved and manifest_path.is_file() and not manifest_path.is_symlink():
        manifest_path.unlink()
    elif preserved and manifest_path.is_file() and not manifest_path.is_symlink():
        # Keep manifest updated with remaining modified owned entries only.
        remaining_files = {
            rel: manifest["files"][rel]
            for rel in manifest["files"]
            if rel in audit["modified"]
        }
        if remaining_files:
            updated = dict(manifest)
            updated["files"] = remaining_files
            manifest_path.write_text(json.dumps(updated, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        else:
            manifest_path.unlink()

    _prune_empty_dirs(target_dir)

    return {
        "ok": True,
        "action": "remove",
        "target": target,
        "applied": True,
        "dryRun": False,
        "removed": removed,
        "preserved": preserved,
        "exitCode": EXIT_OK,
    }


def _atomic_install_or_upgrade(
    target_dir: Path,
    mode: str,
    source_root: Path,
    *,
    is_upgrade: bool,
    rename_fn: Callable[[Path, Path], None] = os.rename,
) -> Dict[str, Any]:
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    stage_parent = Path(tempfile.mkdtemp(prefix=".apploop-stage-", dir=str(target_dir.parent)))
    staged_skill = stage_parent / SKILL_NAME
    backup_dir = stage_parent / "backup"
    moved_backup = False
    try:
        manifest = _stage_skill(mode, source_root, staged_skill)
        if is_upgrade:
            rename_fn(target_dir, backup_dir)
            moved_backup = True
            try:
                rename_fn(staged_skill, target_dir)
            except BaseException:
                # Rollback original installation if replacement fails.
                if moved_backup and backup_dir.exists() and not target_dir.exists():
                    try:
                        os.rename(backup_dir, target_dir)
                    except OSError:
                        pass
                raise
        else:
            rename_fn(staged_skill, target_dir)
        return manifest
    finally:
        shutil.rmtree(stage_parent, ignore_errors=True)


def _handle_install_or_upgrade(
    target: str,
    target_dir: Path,
    mode: str,
    source_root: Path,
    *,
    apply: bool,
    is_upgrade: bool,
    rename_fn: Callable[[Path, Path], None] = os.rename,
) -> Dict[str, Any]:
    if _is_inside_source(target_dir, source_root):
        return _err("DESTINATION_INSIDE_SOURCE", "destination must not be inside the source directory")

    previous_version: Optional[str] = None
    if is_upgrade:
        if not target_dir.exists():
            return _err("NOT_INSTALLED", "cannot upgrade: target skill directory is not installed")
        if not target_dir.is_dir():
            return _err("UNMANAGED_DESTINATION", "cannot upgrade: target path is not a directory")
        manifest, err = _load_manifest(target_dir)
        if err is not None:
            return err
        assert manifest is not None
        previous_version = manifest.get("version")
        audit = _inspect_existing(target_dir, manifest)
        if audit["symlinks"]:
            return _err(
                "SYMLINK_REJECTED",
                "refusing upgrade: unexpected symlink inside managed skill directory",
                files=audit["symlinks"],
            )
        if audit["modified"] or audit["missing"]:
            return _err(
                "MANUAL_EDITS_DETECTED",
                "refusing upgrade: managed files were modified or removed locally",
                modified=audit["modified"],
                missing=audit["missing"],
            )
        if audit["unmanaged"]:
            return _err(
                "UNMANAGED_FILES_PRESENT",
                "refusing upgrade: unmanaged files exist in target skill directory",
                unmanaged=audit["unmanaged"],
            )
    else:
        if target_dir.exists():
            if (target_dir / MANIFEST_NAME).is_file():
                return _err(
                    "ALREADY_INSTALLED",
                    "skill is already installed; pass --upgrade to update it",
                )
            return _err(
                "UNMANAGED_DESTINATION",
                "destination already exists and is not managed by AppLoop",
            )

    if not apply:
        # Stage in a temporary directory to compute exact file count and version without touching destination.
        with tempfile.TemporaryDirectory(prefix="apploop-dryrun-") as tmp:
            staged = Path(tmp) / SKILL_NAME
            try:
                manifest = _stage_skill(mode, source_root, staged)
            except Exception:
                return _err("STAGE_FAILED", "failed to stage skill for dry-run", exit_code=EXIT_EXECUTION)
        res: Dict[str, Any] = {
            "ok": True,
            "action": "upgrade" if is_upgrade else "install",
            "target": target,
            "mode": mode,
            "applied": False,
            "dryRun": True,
            "version": manifest["version"],
            "fileCount": len(manifest["files"]),
            "exitCode": EXIT_OK,
        }
        if previous_version is not None:
            res["previousVersion"] = previous_version
        return res

    try:
        manifest = _atomic_install_or_upgrade(
            target_dir,
            mode,
            source_root,
            is_upgrade=is_upgrade,
            rename_fn=rename_fn,
        )
    except Exception:
        return _err(
            "INSTALL_FAILED",
            "failed to apply skill installation; original state preserved",
            exit_code=EXIT_EXECUTION,
        )

    res = {
        "ok": True,
        "action": "upgrade" if is_upgrade else "install",
        "target": target,
        "mode": mode,
        "applied": True,
        "dryRun": False,
        "version": manifest["version"],
        "fileCount": len(manifest["files"]),
        "exitCode": EXIT_OK,
    }
    if previous_version is not None:
        res["previousVersion"] = previous_version
    return res


def _resolve_mcp_launcher(
    destination: Optional[str],
    mode: str,
    source_root: Path,
    default_roots: Optional[Iterable[Path]] = None,
) -> Tuple[Optional[Path], str, Optional[Dict[str, Any]]]:
    if destination is not None:
        problem = _validate_raw_destination(destination)
        if problem:
            return None, "", _err("INVALID_DESTINATION", problem)
        dest_path = Path(destination).expanduser()
        if dest_path.is_symlink():
            return None, "", _err("SYMLINK_REJECTED", "destination path must not be a symlink")
        candidates = [
            dest_path / "scripts" / SKILL_NAME,
            dest_path / SKILL_NAME / "scripts" / SKILL_NAME,
        ]
        if dest_path.is_file():
            candidates.insert(0, dest_path)
        for cand in candidates:
            if cand.is_file() and not cand.is_symlink():
                return cand.resolve(), "destination", None
        return None, "", _err("LAUNCHER_NOT_FOUND", "no AppLoop launcher found at destination")

    roots = list(default_roots) if default_roots is not None else [
        _default_target_dir("codex"),
        _default_target_dir("claude"),
    ]
    for skill_dir in roots:
        cand = skill_dir / "scripts" / SKILL_NAME
        if cand.is_file() and not cand.is_symlink():
            return cand.resolve(), "installed", None

    if mode == "packaged":
        launcher = source_root / "scripts" / SKILL_NAME
    else:
        launcher = source_root / "bin" / SKILL_NAME
    if launcher.is_file() and not launcher.is_symlink():
        return launcher.resolve(), mode, None
    return None, "", _err("LAUNCHER_NOT_FOUND", "unable to locate AppLoop launcher for MCP config")


def _handle_mcp(
    project: Path,
    destination: Optional[str],
    mode: str,
    source_root: Path,
    *,
    default_roots: Optional[Iterable[Path]] = None,
    profile: Optional[str] = None,
) -> Dict[str, Any]:
    launcher, source_kind, err = _resolve_mcp_launcher(
        destination,
        mode,
        source_root,
        default_roots=default_roots,
    )
    if err is not None or launcher is None:
        return err or _err("LAUNCHER_NOT_FOUND", "unable to locate AppLoop launcher for MCP config")

    resolved_project = project.resolve()
    mcp_config = {
        "mcpServers": {
            SKILL_NAME: {
                "command": str(launcher),
                "args": ["--project", str(resolved_project), "mcp", "serve"] +
                        (["--profile", profile] if profile is not None else []),
            }
        }
    }
    return {
        "ok": True,
        "action": "mcp-config",
        "target": "mcp",
        "readOnly": True,
        "applied": False,
        "launcherSource": source_kind,
        "mcpConfig": mcp_config,
        "exitCode": EXIT_OK,
    }


def run(
    args: argparse.Namespace,
    project: Path,
    *,
    module_file: Optional[Path] = None,
    rename_fn: Callable[[Path, Path], None] = os.rename,
    mcp_default_roots: Optional[Iterable[Path]] = None,
) -> Dict[str, Any]:
    target = getattr(args, "target", None)
    destination = getattr(args, "destination", None)
    apply = bool(getattr(args, "apply", False))
    remove = bool(getattr(args, "remove", False))
    upgrade = bool(getattr(args, "upgrade", False))
    profile = getattr(args, "profile", None)

    if target not in TARGETS:
        return _err("INVALID_ARGS", "unsupported setup target")
    if profile is not None and target != "mcp":
        return _err("INVALID_ARGS", "--profile requires --target mcp")
    if remove and upgrade:
        return _err("INVALID_ARGS", "--remove and --upgrade cannot be used together")

    try:
        mode, source_root = _detect_source_info(module_file=module_file)
    except FileNotFoundError:
        return _err("SOURCE_NOT_FOUND", "unable to locate AppLoop source or packaged skill", exit_code=EXIT_EXECUTION)

    if target == "mcp":
        if remove or upgrade:
            return _err("INVALID_ARGS", "--target mcp is read-only and does not support --remove or --upgrade")
        return _handle_mcp(
            project,
            destination,
            mode,
            source_root,
            default_roots=mcp_default_roots,
            profile=profile,
        )

    target_dir, err = _resolve_target_dir(target, destination)
    if err is not None or target_dir is None:
        return err or _err("INVALID_DESTINATION", "invalid destination")

    if remove:
        return _handle_remove(target, target_dir, apply=apply)

    return _handle_install_or_upgrade(
        target,
        target_dir,
        mode,
        source_root,
        apply=apply,
        is_upgrade=upgrade,
        rename_fn=rename_fn,
    )
