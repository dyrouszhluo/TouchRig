from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from unittest.mock import patch

from apploop import review_geometry
from apploop.extension_api import Fault


SIGNATURE = b"\x89PNG\r\n\x1a\n"


def selection(kind, *points):
    return {"kind": kind, "points": [{"x": x, "y": y} for x, y in points]}


def frame(*nodes, unit="pt", consistency="sameTurn"):
    return {"width": 200, "height": 100, "unit": unit, "nodes": list(nodes),
            "consistency": consistency, "truncated": False}


def node(index, parent, cls, bounds, **attributes):
    return {"index": index, "parent": parent, "class": cls, "bounds": bounds,
            "enabled": True, "clickable": False, "scrollable": False, **attributes}


def _chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def _screenshot(width=120, height=80):
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    top = b"\0" + bytes((40, 100, 170)) * width
    bottom = b"\0" + bytes((170, 100, 40)) * width
    data = zlib.compress(top * (height // 2) + bottom * (height - height // 2))
    return (SIGNATURE + _chunk(b"IHDR", header) + _chunk(b"tEXt", b"Description\0Private metadata")
            + _chunk(b"IDAT", data) + _chunk(b"IEND", b""))


def _pixels(png):
    data = bytearray()
    offset = len(SIGNATURE)
    while offset < len(png):
        length, kind = struct.unpack_from(">I4s", png, offset)
        chunk = png[offset + 8:offset + 8 + length]
        if kind == b"IHDR":
            width, height, depth, color, _, _, interlaced = struct.unpack(">IIBBBBB", chunk)
            assert depth == 8 and color in (2, 6) and interlaced == 0
            stride = 3 if color == 2 else 4
        elif kind == b"IDAT":
            data.extend(chunk)
        offset += 12 + length
    pixels = zlib.decompress(data)
    rows = []
    row_length = width * stride
    previous = bytearray(row_length)
    for offset in range(0, len(pixels), row_length + 1):
        mode = pixels[offset]
        row = bytearray(pixels[offset + 1: offset + 1 + row_length])
        for index, value in enumerate(row):
            left = row[index - stride] if index >= stride else 0
            above = previous[index]
            upper_left = previous[index - stride] if index >= stride else 0
            estimate = left + above - upper_left
            paeth = min((left, above, upper_left), key=lambda item: abs(estimate - item))
            predictor = (0, left, above, (left + above) // 2, paeth)[mode]
            row[index] = (value + predictor) % 256
        rows.append([tuple(row[i:i + 3]) for i in range(0, row_length, stride)])
        previous = row
    assert len(rows) == height
    return rows


class ReviewGeometryTests(unittest.TestCase):
    def setUp(self):
        self.root = node(0, None, "XCUIElementTypeWindow", [0, 0, 200, 100])

    def test_point_picks_foremost_branch_and_deepest_descendant(self):
        frame_data = frame(
            self.root,
            node(1, 0, "XCUIElementTypeButton", [10, 10, 50, 50], identifier="behind"),
            node(2, 1, "XCUIElementTypeButton", [10, 10, 50, 50]),
            node(3, 0, "XCUIElementTypeOther", [10, 10, 50, 50]),
            node(4, 3, "XCUIElementTypeButton", [20, 20, 40, 40], identifier="front.button",
                 label="private text", value="private value", package="private package"),
            node(5, 0, "XCUIElementTypeOther", [0, 0, 200, 100]),
            node(6, 0, "XCUIElementTypeOther", [0, 0, 200, 100], hidden=True),
            node(7, 6, "XCUIElementTypeButton", [10, 10, 50, 50]),
        )
        result = review_geometry.project(frame_data, selection("point", (0.15, 0.25)))
        self.assertEqual(result["coordinates"], {"x": 30, "y": 25, "unit": "pt"})
        self.assertEqual(result["bounds"], [30, 25, 30, 25])
        self.assertEqual(result["hit"]["identifier"], "front.button")
        self.assertEqual([item["index"] for item in result["hierarchy"]], [0, 3, 4])
        self.assertEqual(set(result["hit"]), {"index", "parent", "class", "bounds", "identifier",
                                              "enabled", "clickable", "scrollable"})

    def test_unknown_and_image_only(self):
        for frame_data in (frame(self.root),
                           frame(self.root, node(1, 0, "Button", [0, 0, 200, 100]),
                                 consistency="imageOnly")):
            result = review_geometry.project(frame_data, selection("point", (0.5, 0.5)))
            self.assertIsNone(result["hit"])
            self.assertEqual(result["hierarchy"], [])
            self.assertEqual(result["intersections"], [])

    def test_reversed_rect_and_bounded_intersections(self):
        nodes = [node(index, 0, "android.view.View", [20, 20, 60, 40], clickable=True)
                 for index in range(1, 24)]
        result = review_geometry.project(frame(self.root, *nodes, unit="px", consistency="verifiedWindow"),
                                         selection("rect", (0.4, 0.5), (0.1, 0.2)))
        self.assertEqual(result["bounds"], [20, 20, 80, 50])
        self.assertEqual(result["coordinates"], {"x": 50, "y": 35, "unit": "px"})
        self.assertEqual(result["hit"]["index"], 23)
        self.assertEqual(len(result["intersections"]), 16)

    def test_concave_lasso_uses_actual_polygon_and_crossing_edges(self):
        result = review_geometry.project(
            frame(self.root, node(1, 0, "Button", [30, 40, 50, 50]),
                  node(2, 0, "Button", [100, 40, 120, 50]),
                  node(3, 0, "Button", [30, 25, 140, 30])),
            selection("lasso", (0.1, 0.2), (0.8, 0.2), (0.8, 0.3), (0.3, 0.3),
                      (0.3, 0.8), (0.1, 0.8)),
        )
        self.assertEqual([item["index"] for item in result["intersections"]], [3, 1])

    def test_self_crossing_freehand_selects_both_lobes(self):
        result = review_geometry.project(
            frame(node(0, None, "Button", [70, 10, 80, 20]),
                  node(1, None, "Button", [70, 80, 80, 90])),
            selection("lasso", (0.1, 0.1), (0.9, 0.9), (0.1, 0.9), (0.9, 0.1)),
        )
        self.assertEqual([item["index"] for item in result["intersections"]], [1, 0])

    def test_invalid_frame_and_node_bounds(self):
        for width in (True, 0, float("nan"), 16385):
            with self.subTest(width=width), self.assertRaises(Fault) as raised:
                review_geometry.project({**frame(), "width": width}, selection("point", (0.1, 0.2)))
            self.assertEqual(raised.exception.code, "INVALID_ARGUMENTS")
        result = review_geometry.project(
            frame(self.root, node(1, 0, "Button", [-10, -10, 30, 40]),
                  node(2, 0, "Button", [30, 20, 0, 40]),
                  node(3, 0, "Button", [False, 0, 30, 40]),
                  node(4, 0, "Button", [0, 0, float("inf"), 40])),
            selection("point", (0.1, 0.2)),
        )
        self.assertEqual(result["hit"]["bounds"], [0, 0, 30, 40])

    def test_invalid_selections(self):
        for shape in (
            selection("point"), selection("point", (True, 0)), selection("point", (0, float("nan"))),
            selection("point", (1.01, 0)), selection("point", (0, -0.01)),
            selection("rect", (0.2, 0.2), (0.2, 0.5)),
            selection("lasso", (0, 0), (0.2, 0.2), (0.5, 0.5)),
            selection("lasso", *((0, 0),) * 129),
        ):
            with self.subTest(shape=shape), self.assertRaises(Fault) as raised:
                review_geometry.project(frame(), shape)
            self.assertEqual(raised.exception.code, "INVALID_ARGUMENTS")

    def test_invalid_image_is_rejected_before_rendering(self):
        for image in (b"unknown", SIGNATURE + b"x" * (8 * 1024 * 1024)):
            with patch.object(review_geometry.subprocess, "run") as run, self.assertRaises(Fault) as raised:
                review_geometry.annotate(image, selection("point", (0.4, 0.8)))
            self.assertEqual(raised.exception.code, "REVIEW_MARKUP_UNAVAILABLE")
            run.assert_not_called()


@unittest.skipUnless(sys.platform == "darwin", "Bundled renderer requires macOS CoreGraphics")
class ReviewMarkupTests(unittest.TestCase):
    def test_marks_are_at_image_coordinates_and_metadata_is_removed(self):
        original = _screenshot()
        for shape, (x, y) in (
            (selection("point", (0.75, 0.20)), (90, 16)),
            (selection("rect", (0.2, 0.2), (0.75, 0.70)), (60, 16)),
            (selection("lasso", (0.25, 0.75), (0.5, 0.25), (0.75, 0.75)), (60, 60)),
        ):
            with self.subTest(shape=shape):
                markup = review_geometry.annotate(original, shape)
                self.assertTrue(markup.startswith(SIGNATURE))
                self.assertNotIn(b"Private metadata", markup)
                pixels = _pixels(markup)
                self.assertEqual((len(pixels[0]), len(pixels)), (120, 80))
                red, green, blue = pixels[y][x]
                self.assertGreater(red, 240)
                self.assertGreater(green, 170)
                self.assertLess(blue, 15)
                self.assertEqual(pixels[3][3], (40, 100, 170))
                self.assertEqual(pixels[76][3], (170, 100, 40))

    def test_jpeg_preserves_aspect_ratio_and_position(self):
        with tempfile.TemporaryDirectory() as directory:
            png = Path(directory) / "frame.png"
            jpeg = Path(directory) / "frame.jpeg"
            png.write_bytes(_screenshot())
            subprocess.run(["/usr/bin/sips", "-s", "format", "jpeg", str(png), "--out", str(jpeg)],
                           check=True, capture_output=True, timeout=10)
            original = jpeg.read_bytes()

        rebuilt = review_geometry.comparison_image(original)
        without_marker = _pixels(rebuilt)
        self.assertEqual((len(without_marker[0]), len(without_marker)), (120, 80))
        self.assertLess(without_marker[16][90][0], 80)
        self.assertGreater(without_marker[16][90][2], 130)
        self.assertNotIn(b"Private metadata", rebuilt)
        self.assertEqual(review_geometry.comparison_image(rebuilt), rebuilt)
        markup = review_geometry.annotate(original, selection("point", (0.75, 0.20)))
        pixels = _pixels(markup)
        self.assertEqual((len(pixels[0]), len(pixels)), (120, 80))
        self.assertGreater(pixels[16][90][0], 240)
        self.assertLess(pixels[16][90][2], 15)
        self.assertNotIn(b"Private metadata", markup)

    def test_renderer_rejects_overdimensioned_image(self):
        with self.assertRaises(Fault) as raised:
            review_geometry.annotate(_screenshot(4321, 1), selection("point", (0.4, 0.8)))
        self.assertEqual(raised.exception.code, "REVIEW_MARKUP_UNAVAILABLE")
