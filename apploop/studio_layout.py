"""Validate and store Studio's project-scoped canvas layout."""

import json
import os
from pathlib import Path
import re
import unicodedata

from .core import _atomic_json
from .session_protocol import REQUEST_LIMIT, SESSION_ID, SessionError, open_private, private_directory

_FILENAME = "studio-layout.json"
_KEY = re.compile(r"demo-(?:phone|pad)|[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_LAYOUT_FIELDS = {"version", "configurations", "selected", "hidden", "view", "inspector", "timeline"}
_CONFIG_FIELDS = {"key", "model", "name", "demo", "x", "y", "depth", "path", "scheme", "link",
                  "imported", "template", "manual"}
_MAX_CONFIGURATIONS = 100


def _unique_fields(fields):
    value = dict(fields)
    if len(value) != len(fields):
        raise ValueError("Duplicate JSON field.")
    return value


def _invalid_constant(_):
    raise ValueError("Invalid JSON constant.")


def parse_json(body):
    return json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields,
                      parse_constant=_invalid_constant)


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _number(value, lower, upper):
    return type(value) in (int, float) and lower <= value <= upper


def _text(value, limit):
    return (isinstance(value, str) and len(value) <= limit
            and all(unicodedata.category(character) not in ("Cc", "Cs", "Zl", "Zp") for character in value))


def _validate_configuration(config, project):
    if (not isinstance(config, dict) or config.keys() != _CONFIG_FIELDS
            or not _matches(_KEY, config["key"]) or config["model"] not in ("iphone", "ipad", "android", "avd", "physical", "simulator")
            or not _text(config["name"], 80) or not config["name"].strip()
            or any(type(config[field]) is not bool for field in ("demo", "imported", "template", "manual"))
            or any(not _number(config[field], -1_000_000, 1_000_000) for field in ("x", "y"))
            or type(config["depth"]) is not int or not 0 <= config["depth"] <= _MAX_CONFIGURATIONS
            or config["link"] is not None and not _matches(SESSION_ID, config["link"])):
        raise ValueError("Invalid layout configuration.")

    path, scheme = config["path"], config["scheme"]
    if (not _text(path, 240) or not _text(scheme, 120)
            or scheme and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._ -]*", scheme)
            or config["demo"] and (path or scheme)):
        raise ValueError("Invalid layout build target.")
    if config["model"] not in ("iphone", "ipad") and (
            path or scheme or config["link"] is not None or config["demo"] or not config["imported"]
            or not _matches(SESSION_ID, config["key"])):
        raise ValueError("Attached devices may store only layout and a local reference.")
    if path:
        relative = Path(path)
        if (relative.is_absolute() or ".." in relative.parts or "\\" in path or ":" in path
                or relative.suffix not in (".xcodeproj", ".xcworkspace")):
            raise ValueError("Invalid layout build path.")
        try:
            (project / relative).resolve().relative_to(project)
        except (OSError, RuntimeError, ValueError):
            raise ValueError("Invalid layout build path.") from None


def validate(layout, project):
    if layout is None:
        return
    if (not isinstance(layout, dict) or layout.keys() != _LAYOUT_FIELDS
            or type(layout["version"]) is not int or layout["version"] != 1
            or not isinstance(layout["configurations"], list)
            or len(layout["configurations"]) > _MAX_CONFIGURATIONS
            or not isinstance(layout["hidden"], list) or len(layout["hidden"]) > 100
            or layout["inspector"] is not None and type(layout["inspector"]) is not bool
            or type(layout["timeline"]) is not bool):
        raise ValueError("Invalid canvas layout.")

    keys, links = set(), set()
    for config in layout["configurations"]:
        _validate_configuration(config, project)
        key, link = config["key"], config["link"]
        if key in keys or link is not None and link in links:
            raise ValueError("Duplicate canvas device or session.")
        keys.add(key)
        if link is not None:
            links.add(link)

    selected, hidden, view = layout["selected"], layout["hidden"], layout["view"]
    if (selected is not None and (not _matches(_KEY, selected) or selected not in keys)
            or any(not _matches(SESSION_ID, entry) for entry in hidden)
            or len(set(hidden)) != len(hidden) or not links.isdisjoint(hidden)):
        raise ValueError("Invalid canvas selection or hidden sessions.")
    if view is not None and (
            not isinstance(view, dict) or view.keys() != {"x", "y", "zoom"}
            or not _number(view["zoom"], 0.12, 4)
            or any(not _number(view[field], -10_000_000, 10_000_000) for field in ("x", "y"))):
        raise ValueError("Invalid canvas viewport.")


def load(engine):
    try:
        folder = private_directory(engine.root)
        with os.fdopen(open_private(folder / _FILENAME), "rb") as stream:
            body = stream.read(REQUEST_LIMIT + 1)
        if len(body) <= REQUEST_LIMIT:
            layout = parse_json(body)
            validate(layout, engine.project)
            return layout
    except (OSError, RecursionError, SessionError, ValueError):
        pass
    return None


def save(engine, layout):
    validate(layout, engine.project)
    # Match the serialized format used by the atomic writer and bound later reads.
    if len(json.dumps(layout, allow_nan=False)) > REQUEST_LIMIT:
        raise ValueError("The stored layout exceeds its size limit.")
    engine.root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = private_directory(engine.root, create=True)
    _atomic_json(folder / _FILENAME, layout)
