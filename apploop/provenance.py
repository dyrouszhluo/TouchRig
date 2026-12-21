"""Limited provenance for code-fix comparisons on clean iOS simulators.

These measurements complement UI acceptance. They do not attest to the complete
dependency graph, the cause of a bug, or the identity of a store download.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import stat

from . import __version__

_CODE = frozenset((".swift", ".m", ".mm", ".h", ".hpp", ".c", ".cc", ".cpp",
                   ".xib", ".storyboard", ".xcconfig", ".metal", ".xcdatamodel"))
_IGNORED = frozenset(("build", "DerivedData", "xcuserdata", "node_modules",
                      "Carthage", "Pods", "Verification", "__pycache__"))
_MAX_ENTRIES = 50000
_MAX_BYTES = 1 << 30
_SOURCE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]{0,94}\.(?:swift|m|mm|h|hpp|c|cc|cpp|metal)")


def _unreadable(error):
    raise error


def tree_digest(root: Path, *, source: bool, cancelled) -> str | None:
    """Hash sorted, length-framed names and bytes. Never follow links or open pipes."""
    total = entries = files = 0
    digest = hashlib.sha256(b"touchrig-source-v1" if source else b"touchrig-product-v1")
    try:
        if root.is_symlink() or not root.is_dir():
            return None
        for path, dirs, names, directory in os.fwalk(root, onerror=_unreadable, follow_symlinks=False):
            entries += len(dirs) + len(names)
            if entries > _MAX_ENTRIES:
                return None
            if source:
                dirs[:] = [d for d in dirs if not d.startswith(".") and d not in _IGNORED
                           and not d.endswith((".app", ".framework", ".dSYM"))]
            dirs.sort()
            if any(stat.S_ISLNK(os.stat(d, dir_fd=directory, follow_symlinks=False).st_mode) for d in dirs):
                return None
            for name in sorted(names):
                if source and (name.startswith(".") or
                               (Path(name).suffix not in _CODE and name not in ("project.pbxproj", "Package.resolved"))):
                    continue
                if cancelled():
                    return None
                meta = os.stat(name, dir_fd=directory, follow_symlinks=False)
                total += meta.st_size
                if not stat.S_ISREG(meta.st_mode) or total > _MAX_BYTES:
                    return None
                rel = os.fsencode((Path(path) / name).relative_to(root))
                digest.update(len(rel).to_bytes(4, "big"))
                digest.update(rel)
                digest.update(meta.st_size.to_bytes(8, "big"))
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                with os.fdopen(fd, "rb") as handle:
                    if not os.path.samestat(meta, os.fstat(fd)):
                        return None
                    remaining = meta.st_size
                    while remaining:
                        data = handle.read(min(remaining, 1 << 20))
                        if not data or cancelled():
                            return None
                        digest.update(data)
                        remaining -= len(data)
                    after = os.fstat(fd)
                    if meta.st_mtime_ns != after.st_mtime_ns or meta.st_size != after.st_size:
                        return None
                files += 1
    except (OSError, ValueError, RecursionError):
        return None
    return digest.hexdigest() if files else None


def measure(project, app, simulator, before, variant, cancelled):
    """Bind the same-source build to its actual runtime and disposable device type."""
    unavailable = {"version": 1, "status": "unavailable"}
    if not before:
        return unavailable
    if before != tree_digest(project, source=True, cancelled=cancelled):
        return {**unavailable, "status": "source_changed"}
    runtime = getattr(simulator, "runtime_id", None)
    model = getattr(simulator, "device_type_id", None)
    runtime_build = getattr(simulator, "runtime_build", None)
    if not all(isinstance(value, str) and value for value in (runtime, model, runtime_build)):
        return unavailable
    product = tree_digest(app, source=False, cancelled=cancelled)
    if not product:
        return unavailable
    try:
        info_file = app / "Info.plist"
        if info_file.is_symlink() or info_file.stat().st_size > (1 << 20):
            return unavailable
        with info_file.open("rb") as file:
            info = plistlib.load(file)
        keys = ("CFBundleIdentifier", "DTXcodeBuild", "DTSDKBuild")
        if not isinstance(info, dict) or not all(isinstance(info.get(k), str) and info[k] for k in keys):
            return unavailable
        build = [info[k] for k in keys]
    except (OSError, ValueError, TypeError, plistlib.InvalidFileException):
        return unavailable
    environment = ["touchrig-ios-smoke-v1", __version__, "Debug-iphonesimulator", variant,
                   "disposable-empty", platform.machine(), runtime, runtime_build, model, build]
    return {
        "version": 1, "status": "measured", "sourceDigest": before, "appDigest": product,
        "envFingerprint": hashlib.sha256(json.dumps(environment, separators=(",", ":")).encode()).hexdigest(),
        "configuration": "Debug-iphonesimulator", "dataBaseline": "disposable-empty",
        "runtime": runtime, "deviceType": model,
    }


def build_locations(diagnostics, project):
    """Select a bounded location without compiler output or absolute paths."""
    result = []
    for item in diagnostics[:100] if isinstance(diagnostics, list) else ():
        if not isinstance(item, dict):
            continue
        filename, line = item.get("file"), item.get("line")
        if not isinstance(filename, str) or type(line) is not int or not 1 <= line <= 10000000:
            continue
        try:
            relative = (project / filename).resolve().relative_to(project.resolve())
        except (OSError, RuntimeError, ValueError):
            continue
        if _SOURCE_NAME.fullmatch(relative.name):
            result.append({"file": relative.name, "line": line})
        if len(result) == 5:
            break
    return result
