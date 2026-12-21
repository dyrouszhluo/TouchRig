"""Simulator conditional compilation scanner and opt-in bridge config."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from .extension_api import Fault, tool

BRIDGE_FLAG = "APPLOOP_SIMULATOR_BRIDGE"
CONFIG_REL_PATH = Path("apploop") / "simulator.json"
MAX_CONFIG_BYTES = 4096
MAX_FILE_BYTES = 512 * 1024
MAX_FILES = 1000
MAX_FINDINGS = 500

_SKIP_DIRS = {
    ".git", ".build", "build", "DerivedData", "node_modules",
    ".swiftpm", "Pods", "Carthage",
}
_SWIFT_EXTS = {".swift"}
_OBJC_EXTS = {".m", ".mm", ".h", ".hpp", ".c", ".cc", ".cpp"}
_SOURCE_EXTS = _SWIFT_EXTS | _OBJC_EXTS

_SWIFT_DIR_RE = re.compile(r"^\s*#\s*(if|elseif)\b(.*)$")
_OBJC_DIR_RE = re.compile(r"^\s*#\s*(if|elif|ifdef|ifndef)\b(.*)$")
_SWIFT_SIM_RE = re.compile(r"(!\s*)?targetEnvironment\s*\(\s*simulator\s*\)")
_OBJC_SIM_RE = re.compile(
    r"(!\s*)?(?:defined\s*\(\s*)?(TARGET_OS_SIMULATOR|TARGET_IPHONE_SIMULATOR)\b"
    r"(?:\s*\))?(?:\s*(==|!=)\s*([01]))?"
)
_BRIDGE_RE = re.compile(r"\bAPPLOOP_SIMULATOR_BRIDGE\b")
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/")

TOOLS = [
    tool(
        "conditions_scan",
        "Scan Swift and Objective-C source files for simulator conditional compilation guards.",
        {"path": {"type": "string", "description": "Optional project-relative directory to scan."}},
        required=(),
    ),
]


def _within_root(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root)
    except (OSError, RuntimeError):
        return False


def load_simulator_config(project: Path) -> dict[str, Any]:
    """Load and strictly validate project/apploop/simulator.json. Fails closed."""
    root = Path(project).resolve()
    cfg_dir = root / "apploop"
    cfg_path = root / CONFIG_REL_PATH

    if cfg_dir.is_symlink():
        raise Fault("INVALID_SIMULATOR_CONFIG", "Simulator config directory must not be a symlink.", 2)
    if cfg_path.is_symlink():
        raise Fault("INVALID_SIMULATOR_CONFIG", "Simulator config file must not be a symlink.", 2)
    if not cfg_path.exists():
        return {"present": False, "version": 1, "enableBridge": False}
    if not cfg_path.is_file() or not _within_root(cfg_path, root):
        raise Fault("INVALID_SIMULATOR_CONFIG", "Simulator config must be a regular file inside the project.", 2)

    try:
        size = cfg_path.stat().st_size
        if size > MAX_CONFIG_BYTES:
            raise Fault("INVALID_SIMULATOR_CONFIG", "Simulator config exceeds size limit.", 2)
        raw = cfg_path.read_text(encoding="utf-8")
    except Fault:
        raise
    except (OSError, UnicodeDecodeError):
        raise Fault("INVALID_SIMULATOR_CONFIG", "Simulator config could not be read as UTF-8.", 2)

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        raise Fault("INVALID_SIMULATOR_CONFIG", "Simulator config is not valid JSON.", 2)

    if type(data) is not dict:
        raise Fault("INVALID_SIMULATOR_CONFIG", "Simulator config must be a JSON object.", 2)

    allowed = {"version", "enableBridge"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise Fault("INVALID_SIMULATOR_CONFIG", "Simulator config contains unknown keys.", 2)

    version = data.get("version")
    if type(version) is not int or version != 1:
        raise Fault("INVALID_SIMULATOR_CONFIG", "Simulator config version must be integer 1.", 2)

    enable_bridge = data.get("enableBridge")
    if type(enable_bridge) is not bool:
        raise Fault("INVALID_SIMULATOR_CONFIG", "Simulator config enableBridge must be a boolean.", 2)

    return {"present": True, "version": 1, "enableBridge": enable_bridge}


def simulator_bridge_flags(project: Path, *, configuration: str = "Debug", sdk: str = "iphonesimulator") -> list[str]:
    """Return inherited xcodebuild flags for Debug Simulator builds when opted in."""
    config = load_simulator_config(project)
    if not config["enableBridge"]:
        return []
    if configuration != "Debug" or sdk != "iphonesimulator":
        return []
    return [
        f"OTHER_SWIFT_FLAGS=$(inherited) -D {BRIDGE_FLAG}",
        f"OTHER_CFLAGS=$(inherited) -D {BRIDGE_FLAG}",
    ]


def _resolve_scan_dir(root: Path, rel: Any) -> Path:
    if rel is None or rel == "":
        return root
    if type(rel) is not str or "\x00" in rel or Path(rel).is_absolute():
        raise Fault("INVALID_PATH", "Scan path must be a project-relative directory.", 2)
    current = root
    for part in Path(rel).parts:
        if part in ("", "."):
            continue
        if part == "..":
            raise Fault("INVALID_PATH", "Scan path must not escape the project root.", 2)
        current = current / part
        if current.is_symlink():
            raise Fault("INVALID_PATH", "Scan path must not traverse symlinks.", 2)
    if not current.exists() or not current.is_dir() or not _within_root(current, root):
        raise Fault("INVALID_PATH", "Scan path must be an existing directory inside the project.", 2)
    return current


def _strip_comments(text: str) -> str:
    text = _BLOCK_COMMENT_RE.sub(" ", text)
    idx = text.find("//")
    return text[:idx] if idx >= 0 else text


def _classify_line(line: str, language: str) -> dict[str, Any] | None:
    if language == "swift":
        m = _SWIFT_DIR_RE.match(line)
        if not m:
            return None
        directive, expr = m.group(1), _strip_comments(m.group(2))
        sim = _SWIFT_SIM_RE.search(expr)
        if not sim:
            return None
        polarity = "negated" if sim.group(1) else "positive"
        return {
            "language": "swift", "directive": directive, "kind": "targetEnvironment_simulator",
            "polarity": polarity, "hasBridge": bool(_BRIDGE_RE.search(expr)),
        }

    m = _OBJC_DIR_RE.match(line)
    if not m:
        return None
    directive, expr = m.group(1), _strip_comments(m.group(2))
    sim = _OBJC_SIM_RE.search(expr)
    if not sim:
        return None
    negated = bool(sim.group(1)) or directive == "ifndef"
    op, val = sim.group(3), sim.group(4)
    if (op == "==" and val == "0") or (op == "!=" and val == "1"):
        negated = not negated
    return {
        "language": "objc", "directive": directive, "kind": sim.group(2),
        "polarity": "negated" if negated else "positive",
        "hasBridge": bool(_BRIDGE_RE.search(expr)),
    }


def scan_conditions(project: Path, rel_path: Any = None) -> dict[str, Any]:
    """Scan project source files for simulator guards without exposing raw code."""
    root = Path(project).resolve()
    scan_dir = _resolve_scan_dir(root, rel_path)
    config = load_simulator_config(root)

    findings: list[dict[str, Any]] = []
    files_scanned = 0
    skipped_large = 0
    truncated = False

    for dirpath, dirnames, filenames in os.walk(scan_dir, followlinks=False):
        current = Path(dirpath)
        kept: list[str] = []
        for name in sorted(dirnames):
            if name in _SKIP_DIRS or name.startswith("."):
                continue
            if name.endswith(".xcodeproj") or name.endswith(".xcworkspace"):
                continue
            sub = current / name
            if sub.is_symlink() or not _within_root(sub, root):
                continue
            kept.append(name)
        dirnames[:] = kept

        for name in sorted(filenames):
            if Path(name).suffix.lower() not in _SOURCE_EXTS:
                continue
            fpath = current / name
            if fpath.is_symlink() or not fpath.is_file() or not _within_root(fpath, root):
                continue
            try:
                if fpath.stat().st_size > MAX_FILE_BYTES:
                    skipped_large += 1
                    continue
            except OSError:
                continue

            if files_scanned >= MAX_FILES:
                truncated = True
                break
            files_scanned += 1

            language = "swift" if fpath.suffix.lower() in _SWIFT_EXTS else "objc"
            rel_file = fpath.relative_to(root).as_posix()
            try:
                text = fpath.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue

            for lineno, line in enumerate(text.splitlines(), 1):
                hit = _classify_line(line, language)
                if hit is None:
                    continue
                if len(findings) >= MAX_FINDINGS:
                    truncated = True
                    break
                findings.append({"file": rel_file, "line": lineno, **hit})
            if truncated:
                break
        if truncated:
            break

    positive = sum(1 for f in findings if f["polarity"] == "positive")
    negated = sum(1 for f in findings if f["polarity"] == "negated")
    bridged = sum(1 for f in findings if f["hasBridge"])
    unbridged_negated = sum(1 for f in findings if f["polarity"] == "negated" and not f["hasBridge"])

    return {
        "bridgeFlag": BRIDGE_FLAG, "bridgeEnabled": config["enableBridge"],
        "configPresent": config["present"], "filesScanned": files_scanned,
        "skippedLarge": skipped_large, "truncated": truncated,
        "summary": {
            "total": len(findings), "positive": positive, "negated": negated,
            "bridged": bridged, "unbridgedNegated": unbridged_negated,
        },
        "findings": findings,
    }


def handle(name: str, args: dict[str, Any], project: Path, home: Path) -> dict[str, Any]:
    del home
    if name == "conditions_scan":
        return scan_conditions(project, args.get("path"))
    raise Fault("UNKNOWN_TOOL", "Unknown conditions tool.", 2)
