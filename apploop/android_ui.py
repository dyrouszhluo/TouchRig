"""Bounded, allowlisted Android UI evidence."""

import base64
import re
import struct
from xml.etree import ElementTree
import zlib

from .android_wire import adb
from .extension_api import Fault


PACKAGE = r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+"
RESOURCE_ID = re.compile(rf"{PACKAGE}:id/[A-Za-z_][A-Za-z0-9_]*")
_CLASS = re.compile(r"[A-Za-z_][A-Za-z0-9_.$]*")
_BOUNDS = re.compile(rb"\[(\d{1,5}),(\d{1,5})\]\[(\d{1,5}),(\d{1,5})\]")
_XML_LIMIT = 2 * 1024 * 1024
_PNG_LIMIT = 8 * 1024 * 1024
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _ui_unavailable():
    return Fault("ANDROID_UI_UNAVAILABLE", "Android did not return a usable UI hierarchy.", 3)


def hierarchy(serial, *, package=None, timeout=15):
    status, output = adb("exec-out", "uiautomator", "dump", "/dev/tty", serial=serial,
                         timeout=timeout, limit=_XML_LIMIT)
    end = output.rfind(b"</hierarchy>")
    start = output.find(b"<hierarchy")
    if status or start < 0 or end < start or b"<!" in output[:end]:
        raise _ui_unavailable()
    try:
        root = ElementTree.fromstring(output[start:end + len(b"</hierarchy>")])
    except ElementTree.ParseError:
        raise _ui_unavailable() from None
    if root.tag != "hierarchy":
        raise _ui_unavailable()
    elements = list(root.iter("node"))
    if not elements:
        raise _ui_unavailable()
    if len(elements) > 4096:
        raise Fault("ANDROID_UI_LIMIT", "Android returned too many UI nodes.", 4)
    nodes = []
    for element in elements:
        attrs = element.attrib
        if package is not None and attrs.get("package") != package:
            continue
        node = {"clickable": attrs.get("clickable") == "true",
                "enabled": attrs.get("enabled") == "true"}
        resource_id = attrs.get("resource-id", "")
        if len(resource_id) <= 240 and RESOURCE_ID.fullmatch(resource_id):
            node["resourceId"] = resource_id
        class_name = attrs.get("class", "")
        if len(class_name) <= 160 and _CLASS.fullmatch(class_name):
            node["class"] = class_name
        bounds = _BOUNDS.fullmatch(attrs.get("bounds", "").encode())
        if bounds:
            left, top, right, bottom = map(int, bounds.groups())
            if left < right <= 16384 and top < bottom <= 16384:
                node["bounds"] = [left, top, right, bottom]
        nodes.append(node)
    return nodes


def _png_chunks(png):
    """Validate the container and discard ancillary metadata."""
    if not png.startswith(_PNG_SIGNATURE):
        raise ValueError
    offset = len(_PNG_SIGNATURE)
    chunks = []
    width = height = row_size = 0
    image = None
    while offset + 12 <= len(png):
        size, kind = struct.unpack_from(">I4s", png, offset)
        end = offset + 12 + size
        if end > len(png):
            break
        data = png[offset + 8:end - 4]
        if zlib.crc32(kind + data) != struct.unpack_from(">I", png, end - 4)[0]:
            break
        if offset == len(_PNG_SIGNATURE):
            if kind != b"IHDR" or size != 13:
                break
            width, height, depth, color, compression, filtering, interlace = struct.unpack(">IIBBBBB", data)
            if (not 0 < width <= 4320 or not 0 < height <= 4320 or width * height > 12_000_000
                    or depth != 8 or color not in (2, 6) or compression or filtering or interlace):
                break
            row_size = width * (3 if color == 2 else 4) + 1
            image = zlib.decompressobj()
            remaining = height * row_size
            chunks.append(png[offset:end])
        elif kind == b"IDAT":
            if image.eof:
                break
            pixels = image.decompress(data, remaining + 1)
            row_offset = (-((height * row_size) - remaining)) % row_size
            if (len(pixels) > remaining or image.unused_data
                    or any(value > 4 for value in pixels[row_offset::row_size])):
                break
            remaining -= len(pixels)
            chunks.append(png[offset:end])
        elif kind == b"IEND":
            if size == remaining == 0 and image.eof and end == len(png):
                return width, height, _PNG_SIGNATURE + b"".join(chunks) + png[offset:end]
            break
        elif not kind[:1].islower() or kind in (b"acTL", b"fcTL", b"fdAT"):
            break
        offset = end
    raise ValueError


def preview(serial):
    status, png = adb("exec-out", "screencap", "-p", serial=serial, limit=_PNG_LIMIT)
    try:
        if status:
            raise ValueError
        width, height, png = _png_chunks(png)
    except (ValueError, zlib.error):
        raise Fault("ANDROID_PREVIEW_UNAVAILABLE", "Android did not return a usable PNG.", 3) from None
    return {"mimeType": "image/png", "width": width, "height": height,
            "data": base64.b64encode(png).decode("ascii")}
