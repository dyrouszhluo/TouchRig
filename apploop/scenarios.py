from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_ALLOWED_CAMERA = frozenset({"qr", "blank"})
_ALLOWED_STATUS = frozenset({200, 401, 403, 408, 500})
_TOP_KEYS = frozenset({"version", "name", "app", "camera", "network", "steps"})
_APP_KEYS = frozenset({"path", "scheme"})
_NET_KEYS = frozenset({"status"})
_UI_EXPECT_KEYS = frozenset({"visible", "absent"})


def _builtin_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "examples" / "scan-login" / "scenarios"


def _validate_slug(name: str) -> str:
    if not isinstance(name, str) or not _SLUG_RE.match(name):
        raise ValueError(f"invalid scenario name: {name!r}")
    return name


def _check_no_symlink_escape(root: Path, rel_parts: tuple[str, ...]) -> Path:
    if root.is_symlink():
        raise ValueError(f"symlink root not allowed: {root}")
    resolved_root = root.resolve()
    cur = root
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"symlink path not allowed: {cur}")
    resolved = cur.resolve()
    try:
        resolved.relative_to(resolved_root)
    except ValueError as exc:
        raise ValueError(f"path escapes root: {cur}") from exc
    return cur


def _validate_app_path(path_val: Any) -> str:
    if not isinstance(path_val, str) or not path_val or "\x00" in path_val:
        raise ValueError("app.path must be a non-empty string")
    if path_val == "@sample":
        return path_val
    p = Path(path_val)
    if p.is_absolute() or ".." in p.parts:
        raise ValueError(f"app.path must be project-relative or '@sample': {path_val!r}")
    return path_val


def _validate_scenario(data: Any, expected_name: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("scenario must be a JSON object")
    if set(data.keys()) != _TOP_KEYS:
        raise ValueError(f"scenario keys must be exactly {sorted(_TOP_KEYS)}")

    version = data["version"]
    if isinstance(version, bool) or version != 1:
        raise ValueError("scenario version must be 1")

    name = _validate_slug(data["name"])
    if name != expected_name:
        raise ValueError(f"scenario name {name!r} does not match {expected_name!r}")

    app = data["app"]
    if not isinstance(app, dict) or set(app.keys()) != _APP_KEYS:
        raise ValueError("scenario app must have exact keys 'path' and 'scheme'")
    _validate_app_path(app["path"])
    if not isinstance(app["scheme"], str) or not app["scheme"].strip():
        raise ValueError("scenario app.scheme must be a non-empty string")

    camera = data["camera"]
    if camera not in _ALLOWED_CAMERA:
        raise ValueError(f"scenario camera must be one of {sorted(_ALLOWED_CAMERA)}")

    network = data["network"]
    if not isinstance(network, dict) or set(network.keys()) != _NET_KEYS:
        raise ValueError("scenario network must have exact key 'status'")
    status = network["status"]
    if isinstance(status, bool) or not isinstance(status, int) or status not in _ALLOWED_STATUS:
        raise ValueError(f"scenario network.status must be one of {sorted(_ALLOWED_STATUS)}")

    steps = data["steps"]
    if not isinstance(steps, list) or len(steps) < 4:
        raise ValueError("scenario steps must have tap, play, expect requests, and >=1 UI expect")

    s0 = steps[0]
    if not isinstance(s0, dict) or set(s0.keys()) != {"tap"} or not isinstance(s0["tap"], str) or not s0["tap"].strip():
        raise ValueError("steps[0] must be {'tap': '<non-empty>'}")

    s1 = steps[1]
    if not isinstance(s1, dict) or set(s1.keys()) != {"play"} or s1["play"] != "camera":
        raise ValueError("steps[1] must be {'play': 'camera'}")

    s2 = steps[2]
    if not isinstance(s2, dict) or set(s2.keys()) != {"expect"} or not isinstance(s2["expect"], dict):
        raise ValueError("steps[2] must be {'expect': {'requests': <int>}}")
    req_expect = s2["expect"]
    if set(req_expect.keys()) != {"requests"}:
        raise ValueError("steps[2].expect must have exact key 'requests'")
    req_count = req_expect["requests"]
    if isinstance(req_count, bool) or not isinstance(req_count, int):
        raise ValueError("steps[2].expect.requests must be an int")
    expected_reqs = 1 if camera == "qr" else 0
    if req_count != expected_reqs:
        raise ValueError(f"camera={camera!r} requires requests=={expected_reqs}, got {req_count}")

    for idx, step in enumerate(steps[3:], start=3):
        if not isinstance(step, dict) or set(step.keys()) != {"expect"} or not isinstance(step["expect"], dict):
            raise ValueError(f"steps[{idx}] must be an expect step")
        exp = step["expect"]
        if len(exp) != 1:
            raise ValueError(f"steps[{idx}].expect must have exactly one key")
        key, val = next(iter(exp.items()))
        if key not in _UI_EXPECT_KEYS or not isinstance(val, str) or not val.strip():
            raise ValueError(f"steps[{idx}].expect must be visible or absent with non-empty target")

    return data


def _read_json(path: Path) -> Any:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"failed to read scenario {path}: {exc}") from exc
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON in scenario {path}: {exc}") from exc


def load(project: Path, name: str) -> dict[str, Any]:
    slug = _validate_slug(name)
    proj = Path(project)

    proj_dir = proj / ".apploop" / "scenarios"
    if (proj / ".apploop").is_symlink() or proj_dir.is_symlink():
        raise ValueError("symlink in project scenarios directory is not allowed")

    proj_file = _check_no_symlink_escape(proj, (".apploop", "scenarios", f"{slug}.json"))
    if proj_file.exists():
        if not proj_file.is_file():
            raise ValueError(f"scenario path is not a file: {proj_file}")
        return _validate_scenario(_read_json(proj_file), slug)

    bdir = _builtin_dir()
    builtin_file = _check_no_symlink_escape(bdir, (f"{slug}.json",))
    if builtin_file.exists():
        if not builtin_file.is_file():
            raise ValueError(f"builtin scenario path is not a file: {builtin_file}")
        return _validate_scenario(_read_json(builtin_file), slug)

    raise ValueError(f"scenario not found: {slug!r}")


def list_scenarios(project: Path) -> list[dict[str, Any]]:
    proj = Path(project)
    found: dict[str, dict[str, Any]] = {}

    bdir = _builtin_dir()
    if bdir.is_dir():
        for entry in sorted(bdir.iterdir()):
            if entry.suffix != ".json":
                continue
            slug = _validate_slug(entry.stem)
            _check_no_symlink_escape(bdir, (entry.name,))
            sc = _validate_scenario(_read_json(entry), slug)
            found[slug] = {
                "name": sc["name"],
                "camera": sc["camera"],
                "network": sc["network"],
                "app": sc["app"],
                "source": "builtin",
            }

    if (proj / ".apploop").is_symlink():
        raise ValueError("symlink .apploop directory is not allowed")
    pdir = proj / ".apploop" / "scenarios"
    if pdir.is_symlink():
        raise ValueError("symlink .apploop/scenarios directory is not allowed")
    if pdir.is_dir():
        for entry in sorted(pdir.iterdir()):
            if entry.suffix != ".json":
                continue
            slug = _validate_slug(entry.stem)
            _check_no_symlink_escape(proj, (".apploop", "scenarios", entry.name))
            sc = _validate_scenario(_read_json(entry), slug)
            found[slug] = {
                "name": sc["name"],
                "camera": sc["camera"],
                "network": sc["network"],
                "app": sc["app"],
                "source": "project",
            }

    return [found[k] for k in sorted(found)]
