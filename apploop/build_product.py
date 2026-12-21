"""Standalone app compilation shared by CLI and MCP."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import tempfile
from typing import Any


def _diagnostic_file(file: str, project: Path, derived: Path) -> str:
    if not file:
        return file
    path = Path(file)
    if not path.is_absolute():
        return path.as_posix() if ".." not in path.parts else path.name
    try:
        resolved = path.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return path.name
    for root in (project, derived):
        if resolved.is_relative_to(root):
            return resolved.relative_to(root).as_posix()
    return path.name


def build_product(
    project: Path, *, path: str | None = None, scheme: str | None = None,
    variant: str = "fixed",
) -> dict[str, Any]:
    """Compile and persist an app bundle from a trusted project."""
    from .build import build as run_build
    from .build import discover

    if path is not None:
        rel = Path(path)
        if rel.is_absolute() or ".." in rel.parts:
            return {
                "error": {"code": "INVALID_PATH", "message": "Build --path must be relative inside project"},
                "exitCode": 2,
            }
        try:
            (project / rel).resolve().relative_to(project.resolve())
        except (OSError, RuntimeError, ValueError):
            return {
                "error": {"code": "INVALID_PATH", "message": "Build --path escapes project root"},
                "exitCode": 2,
            }

    try:
        candidates = discover(project)
    except (OSError, ValueError, RuntimeError) as exc:
        return {
            "error": {"code": "DISCOVERY_FAILED", "message": f"Could not discover Xcode targets: {exc}"},
            "exitCode": 2,
        }
    matches = candidates
    if path is not None:
        norm_path = Path(path).as_posix()
        matches = [c for c in matches if Path(c.get("path", "")).as_posix() == norm_path]
    if scheme is not None:
        matches = [c for c in matches if c.get("scheme") == scheme]

    if len(matches) == 0:
        return {
            "error": {"code": "NOT_FOUND", "message": f"No matching Xcode project or scheme under {project}. Check --project, --path, and --scheme."},
            "exitCode": 2,
        }
    if len(matches) > 1:
        desc = ", ".join(f"{c.get('path')}:{c.get('scheme')}" for c in matches)
        return {
            "error": {
                "code": "AMBIGUOUS_PROJECT",
                "message": f"Multiple Xcode projects/schemes match ({desc}); pass --path and/or --scheme",
            },
            "exitCode": 2,
        }

    chosen = matches[0]
    try:
        with tempfile.TemporaryDirectory(prefix="apploop-build-") as tmp:
            derived = Path(tmp).resolve()
            result = run_build(project, chosen["path"], chosen["scheme"], derived,
                               variant, lambda: False)
            project_root = project.resolve()
            result["diagnostics"] = [
                {**diagnostic, "file": _diagnostic_file(diagnostic["file"], project_root, derived)}
                for diagnostic in result["diagnostics"]
            ]
            if not result["ok"]:
                if "processExitCode" in result:
                    result["exitCode"] = 4
                return {**result, "app": None}

            app = Path(result["app"]).resolve()
            if not app.is_dir() or app.suffix != ".app" or not app.is_relative_to(derived):
                raise ValueError("Build did not return an app bundle inside DerivedData.")

            home = Path(os.environ.get("APPLOOP_HOME") or
                        Path.home() / "Library" / "Application Support" / "AppLoop")
            products = home.expanduser().resolve() / "builds"
            products.mkdir(mode=0o700, parents=True, exist_ok=True)
            destination = Path(tempfile.mkdtemp(prefix="build-", dir=products))
            try:
                product = destination / app.name
                shutil.copytree(app, product, symlinks=True)
                return {**result, "app": str(product)}
            except BaseException:
                shutil.rmtree(destination, ignore_errors=True)
                raise
    except (OSError, RuntimeError, ValueError) as exc:
        return {"error": {"code": "BUILD_FAILED", "message": str(exc)}, "exitCode": 4}
