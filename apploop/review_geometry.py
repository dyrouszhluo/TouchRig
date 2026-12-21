"""Project normalized walkthrough selections onto frame evidence and render PNGs."""

import json
from pathlib import Path
import re
import struct
import subprocess

from .extension_api import Fault


_MAX_INPUT = 8 * 1024 * 1024
_MAX_OUTPUT = 16 * 1024 * 1024
_MAX_VIEWPORT = 16384
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_CLASS = re.compile(r"[A-Za-z_][A-Za-z0-9_.$-]{0,159}")
_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:/@#$-]{1,240}")
_CONTAINERS = {
    "any", "application", "container", "decorview", "dialog", "frame", "group",
    "layout", "other", "pane", "root", "rootview", "view", "viewgroup", "window",
    "hierarchy", "scrollview", "collectionview", "table", "recyclerview", "unknown",
}


def _invalid(message):
    return Fault("INVALID_ARGUMENTS", message, 2)


def _bounded_number(value, lower, upper):
    return type(value) in (int, float) and lower <= value <= upper


def _cross(a, b, c):
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _bounds(points):
    xs, ys = zip(*points)
    return min(xs), min(ys), max(xs), max(ys)


def _edges(points):
    return zip(points, (*points[1:], points[0]))


def _encloses_area(points):
    # Across a band between consecutive vertex heights, each edge crosses
    # along a straight line. Coincident crossings cancel under the even-odd
    # rule. A remaining crossing marks the boundary of a nonempty interior.
    heights = sorted({y for _, y in points})
    edges = [(a, b) if a[1] < b[1] else (b, a)
             for a, b in _edges(points) if a[1] != b[1]]
    for top, bottom in zip(heights, heights[1:]):
        crossings = set()
        for (x0, y0), (x1, y1) in edges:
            if y0 <= top and bottom <= y1:
                line = tuple(x0 + (x1 - x0) * ((y - y0) / (y1 - y0)) for y in (top, bottom))
                crossings.symmetric_difference_update((line,))
        if crossings:
            return True
    return False


def _selection(selection):
    if not isinstance(selection, dict):
        raise _invalid("Provide a normalized review selection.")
    kind, points = selection.get("kind"), selection.get("points")
    counts = {"point": (1, 1), "rect": (2, 2), "lasso": (3, 128)}
    if not isinstance(kind, str) or kind not in counts or not isinstance(points, list):
        raise _invalid("Review selection has an invalid kind or point count.")
    minimum, maximum = counts[kind]
    if not minimum <= len(points) <= maximum:
        raise _invalid("Review selection has an invalid kind or point count.")
    normalized = []
    for point in points:
        if (not isinstance(point, dict) or set(point) != {"x", "y"}
                or any(not _bounded_number(point[axis], 0, 1) for axis in ("x", "y"))):
            raise _invalid("Review selection coordinates must be numbers between 0 and 1.")
        normalized.append((float(point["x"]), float(point["y"])))
    if kind == "rect":
        left, top, right, bottom = _bounds(normalized)
        if left == right or top == bottom:
            raise _invalid("Review rectangle must have positive width and height.")
    if kind == "lasso" and not _encloses_area(normalized):
        raise _invalid("Review lasso must enclose a nonzero area.")
    return kind, normalized


def _contains(bounds, point):
    left, top, right, bottom = bounds
    return left <= point[0] <= right and top <= point[1] <= bottom


def _overlap(a, b):
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def _segments_intersect(a, b, c, d):
    return (_overlap(_bounds((a, b)), _bounds((c, d)))
            and _cross(a, b, c) * _cross(a, b, d) <= 0
            and _cross(c, d, a) * _cross(c, d, b) <= 0)


def _inside_polygon(point, polygon):
    x, y = point
    inside = False
    for a, b in _edges(polygon):
        if (a[1] > y) != (b[1] > y):
            crossing = a[0] + (b[0] - a[0]) * (y - a[1]) / (b[1] - a[1])
            if x < crossing:
                inside = not inside
    return inside


def _intersects_polygon(bounds, polygon):
    if any(_contains(bounds, point) for point in polygon):
        return True
    left, top, right, bottom = bounds
    corners = ((left, top), (right, top), (right, bottom), (left, bottom))
    if _inside_polygon(corners[0], polygon):
        return True
    return any(_segments_intersect(a, b, c, d)
               for a, b in _edges(polygon) for c, d in _edges(corners))


def _index(value):
    return type(value) is int and 0 <= value <= 2**31 - 1


def _safe_nodes(raw_nodes, width, height):
    nodes, hidden = {}, set()
    parents = {}
    for raw in raw_nodes:
        if not isinstance(raw, dict) or not _index(raw.get("index")):
            continue
        index, parent = raw["index"], raw.get("parent")
        if index in parents or raw.get("hidden") is True or raw.get("visible") is False:
            hidden.add(index)
        parents[index] = parent if _index(parent) else None
        cls, bounds = raw.get("class"), raw.get("bounds")
        if (not isinstance(cls, str) or not _CLASS.fullmatch(cls)
                or not isinstance(bounds, (list, tuple)) or len(bounds) != 4
                or not all(_bounded_number(value, -_MAX_VIEWPORT, _MAX_VIEWPORT) for value in bounds)):
            continue
        left, top, right, bottom = bounds
        clipped = [max(0, left), max(0, top), min(width, right), min(height, bottom)]
        if clipped[0] >= clipped[2] or clipped[1] >= clipped[3]:
            continue
        node = {"index": index, "parent": parents[index], "class": cls, "bounds": clipped,
                **{role: raw.get(role) is True for role in ("enabled", "clickable", "scrollable")}}
        identifier = raw.get("identifier")
        if isinstance(identifier, str) and _IDENTIFIER.fullmatch(identifier):
            node["identifier"] = identifier
        nodes[index] = node

    def ancestry(index):
        path = []
        seen = set()
        while index is not None and index in parents:
            if index in seen or index in hidden:
                return ()
            seen.add(index)
            path.append(index)
            index = parents[index]
        return tuple(reversed(path))

    ordered = [(ancestry(index), node) for index, node in nodes.items()]
    ordered.sort(key=lambda entry: entry[0], reverse=True)
    return nodes, [(path, node) for path, node in ordered if path]


def _meaningful(node):
    role = node["class"].split(".")[-1].removeprefix("XCUIElementType").lower()
    return (node["clickable"] or "identifier" in node
            or (role not in _CONTAINERS and not role.endswith("layout")))


def project(frame, selection):
    """Map a point, rectangle or lasso from screen fractions to pt or px.

    Higher sibling indexes are foremost. For regions, the hit is the foremost
    meaningful intersection and coordinates describe the bounds center. Only
    the selected ancestry and at most 16 safe intersecting nodes are returned.
    """
    kind, points = _selection(selection)
    if not isinstance(frame, dict):
        raise _invalid("Provide review frame geometry.")
    width, height, unit = frame.get("width"), frame.get("height"), frame.get("unit")
    consistency = frame.get("consistency")
    raw_nodes = frame.get("nodes")
    if (not _bounded_number(width, 0, _MAX_VIEWPORT) or width == 0
            or not _bounded_number(height, 0, _MAX_VIEWPORT) or height == 0
            or unit not in ("pt", "px") or consistency not in ("sameTurn", "verifiedWindow", "imageOnly")
            or not isinstance(raw_nodes, list) or len(raw_nodes) > 350):
        raise _invalid("Review frame geometry is invalid.")
    device_points = [(x * width, y * height) for x, y in points]
    bounds = _bounds(device_points)
    left, top, right, bottom = bounds
    coordinates = {"x": (left + right) / 2, "y": (top + bottom) / 2, "unit": unit}
    nodes, ordered = _safe_nodes(raw_nodes if consistency != "imageOnly" else [], width, height)
    hierarchy, intersections = [], []
    for path, node in ordered:
        if not _meaningful(node) or not _overlap(bounds, node["bounds"]):
            continue
        if kind == "lasso" and not _intersects_polygon(node["bounds"], device_points):
            continue
        if not intersections:
            hierarchy = [nodes[index] for index in path if index in nodes]
        intersections.append(node)
        if len(intersections) == 16:
            break
    return {"kind": kind, "points": [{"x": x, "y": y} for x, y in points],
            "coordinates": coordinates, "bounds": list(bounds),
            "hit": intersections[0] if intersections else None,
            "hierarchy": hierarchy, "intersections": intersections}


def annotate(image, selection):
    """Return an independent PNG with a high-contrast selection overlay.

    The bundled macOS renderer receives normalized coordinates and bounded
    screenshot bytes over stdin. It never opens a caller-supplied path.
    """
    return _render(image, *_selection(selection))


def comparison_image(image):
    """Preserve the actual repaired pixels, without drawing over the fix."""
    if isinstance(image, bytes) and image.startswith(_PNG_SIGNATURE) and len(image) <= _MAX_INPUT:
        return image
    return _render(image, "plain", [])


def _render(image, kind, points):
    error = Fault("REVIEW_MARKUP_UNAVAILABLE", "Could not render the review selection as PNG.")
    if (not isinstance(image, bytes) or not 0 < len(image) <= _MAX_INPUT
            or not image.startswith((_PNG_SIGNATURE, b"\xff\xd8\xff"))):
        raise error
    options = json.dumps({"kind": kind, "points": points}).encode("ascii")
    command = ["/usr/bin/swift", str(Path(__file__).resolve().with_name("review_overlay.swift"))]
    try:
        result = subprocess.run(command, input=struct.pack(">I", len(options)) + options + image,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        raise error from None
    if result.returncode or len(result.stdout) > _MAX_OUTPUT or not result.stdout.startswith(_PNG_SIGNATURE):
        raise error
    return result.stdout
