from __future__ import annotations

import fnmatch
import shutil
from pathlib import Path

EXCLUDED_DIRS = frozenset(
    {
        ".git",
        ".gradle",
        ".kotlin",
        ".idea",
        ".cxx",
        ".externalNativeBuild",
        ".android",
        ".sdk",
        "out",
        ".DS_Store",
        ".build",
        "DerivedData",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".swiftpm",
        "xcuserdata",
        ".cache",
        "Caches",
        "build",
        "node_modules",
        ".venv",
        "venv",
    }
)

EXCLUDED_FILE_PATTERNS = (
    ".DS_Store",
    ".apploop-manifest.json",
    "local.properties",
    "*.class",
    "*.dex",
    "*.o",
    "*.jks",
    "*.keystore",
    "*.apk",
    "*.aab",
    "*.ipa",
    "*.xcarchive",
    "*.pyc",
    "*.pyo",
    "*.xcresult",
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.keychain",
    "*.keychain-db",
    "id_rsa",
    "id_ecdsa",
    "id_ed25519",
    "*.mobileprovision",
    "*.cer",
    "*.p8",
    "*credentials*",
    "*secret*",
    "*.netrc",
    "*.log",
    "*.tmp",
)


def _is_excluded_name(name: str, is_dir: bool) -> bool:
    if is_dir:
        return name.lower() in {item.lower() for item in EXCLUDED_DIRS} or name.lower().endswith((".xcresult", ".xcarchive"))
    lower = name.lower()
    for pattern in EXCLUDED_FILE_PATTERNS:
        if fnmatch.fnmatch(lower, pattern.lower()):
            return True
    return False


def _copy_filtered_tree(src: Path, dst: Path) -> None:
    for entry in sorted(src.iterdir(), key=lambda p: p.name):
        if entry.is_symlink():
            continue
        is_dir = entry.is_dir()
        if _is_excluded_name(entry.name, is_dir):
            continue
        target = dst / entry.name
        if is_dir:
            target.mkdir()
            _copy_filtered_tree(entry, target)
        elif entry.is_file():
            shutil.copy2(entry, target)
