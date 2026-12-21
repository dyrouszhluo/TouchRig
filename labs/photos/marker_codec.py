#!/usr/bin/env python3
"""Zero-dependency PNG generator and visual color-block marker codec for P06.

Encodes a unique hex marker (e.g. 'A1B2C3D4') as a row of 8 large (32x32) RGB
color blocks in the top-left of a 320x240 image. Each hex nibble (0..15) maps
to a high-contrast 4-bit RGB color so the marker survives lossy compression
(JPEG/HEIF/H.264) and can be decoded by both Python and iOS Swift CoreGraphics.
"""

from __future__ import annotations

import hashlib
import struct
import zlib
from pathlib import Path
from typing import Tuple

WIDTH = 320
HEIGHT = 240
BLOCK_SIZE = 32
MARKER_NIBBLES = 8  # 32-bit marker (8 hex chars)

# 16 high-contrast colors indexed by nibble 0..15.
# Bit 3 -> R high/low, Bit 2 -> G high/low, Bit 1 -> B high/low, Bit 0 -> mid boost
def nibble_to_rgb(nibble: int) -> Tuple[int, int, int]:
    if not 0 <= nibble <= 15:
        raise ValueError(f"nibble out of range: {nibble}")
    r = 220 if (nibble & 0b1000) else 35
    g = 220 if (nibble & 0b0100) else 35
    b = 220 if (nibble & 0b0010) else 35
    if nibble & 0b0001:
        # Distinguish odd/even by shifting the low channel(s) to 128 or high to 150
        r = 160 if r == 220 else 100
        g = 160 if g == 220 else 100
        b = 160 if b == 220 else 100
    return (r, g, b)


PALETTE = [nibble_to_rgb(i) for i in range(16)]


def rgb_to_nibble(r: int, g: int, b: int) -> int:
    best_idx = 0
    best_dist = 10**9
    for idx, (pr, pg, pb) in enumerate(PALETTE):
        dist = (r - pr) ** 2 + (g - pg) ** 2 + (b - pb) ** 2
        if dist < best_dist:
            best_dist = dist
            best_idx = idx
    return best_idx


def make_marker(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:MARKER_NIBBLES].upper()


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    chunk = chunk_type + data
    crc = zlib.crc32(chunk) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk + struct.pack(">I", crc)


def generate_marked_png(marker: str, output_path: Path) -> Path:
    marker = marker.upper()
    if len(marker) != MARKER_NIBBLES or any(c not in "0123456789ABCDEF" for c in marker):
        raise ValueError(f"marker must be {MARKER_NIBBLES} hex chars, got: {marker!r}")

    nibbles = [int(c, 16) for c in marker]
    bg = (24, 28, 36)

    raw_rows = bytearray()
    for y in range(HEIGHT):
        raw_rows.append(0)  # PNG filter type 0 (None)
        if y < BLOCK_SIZE:
            for x in range(WIDTH):
                idx = x // BLOCK_SIZE
                if idx < MARKER_NIBBLES:
                    r, g, b = PALETTE[nibbles[idx]]
                else:
                    r, g, b = bg
                raw_rows.extend((r, g, b))
        else:
            raw_rows.extend(bytes(bg) * WIDTH)

    ihdr = struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, 2, 0, 0, 0)  # 8-bit RGB
    idat = zlib.compress(bytes(raw_rows), level=6)
    text = f"AppLoopMarker\x00{marker}".encode("latin-1")

    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"tEXt", text)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(png_bytes)
    return output_path


def decode_marked_png(png_path: Path) -> str:
    data = png_path.read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Not a valid PNG file")

    pos = 8
    width = height = 0
    idat_parts = []
    while pos < len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        cdata = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            width, height, bit_depth, color_type = struct.unpack(">IIBB", cdata[:10])
            if bit_depth != 8 or color_type != 2:
                raise ValueError(f"Unsupported PNG format: depth={bit_depth}, type={color_type}")
        elif ctype == b"IDAT":
            idat_parts.append(cdata)
        elif ctype == b"IEND":
            break

    raw = zlib.decompress(b"".join(idat_parts))
    stride = 1 + width * 3
    sample_y = BLOCK_SIZE // 2
    row_offset = sample_y * stride + 1

    chars = []
    for idx in range(MARKER_NIBBLES):
        sample_x = idx * BLOCK_SIZE + BLOCK_SIZE // 2
        px = row_offset + sample_x * 3
        r, g, b = raw[px], raw[px + 1], raw[px + 2]
        chars.append(f"{rgb_to_nibble(r, g, b):X}")
    return "".join(chars)
