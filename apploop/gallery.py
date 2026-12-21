"""Safe iOS Simulator Photo Library media import via xcrun simctl addmedia."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import zlib
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from .session_protocol import SessionError

MAX_MEDIA_BYTES = 30 * 1024 * 1024  # 30 MiB
LAYER_NAME = "simctl-addmedia"

_UUID_RE = re.compile(
    r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
)
_DISALLOWED_UDIDS = {"booted", "all"}

_EXT_TO_FORMAT = {
    ".png": ("png", "image/png", "image"),
    ".jpg": ("jpeg", "image/jpeg", "image"),
    ".jpeg": ("jpeg", "image/jpeg", "image"),
    ".mp4": ("mp4", "video/mp4", "video"),
    ".mov": ("mov", "video/quicktime", "video"),
}

_MP4_BRANDS = {
    b"isom", b"iso2", b"iso3", b"iso4", b"iso5", b"iso6",
    b"mp41", b"mp42", b"avc1", b"M4V ", b"M4A ", b"dash", b"MSNV", b"f4v ",
}
_MOV_BRANDS = {b"qt  "}

_PROVIDER_DIR = Path(__file__).resolve().parent.parent / "providers" / "gallery"
_MOVIE_SWIFT = _PROVIDER_DIR / "make_movie.swift"
_MOVIE = _PROVIDER_DIR / "sample.mp4"
_MOVIE_SHA256 = "ef46c7ca3cfbf86ba57c3cc07aac57a3b10c50b7d4a17fbe1003c7d874774ad6"

Runner = Callable[..., subprocess.CompletedProcess]


def validate_udid(udid: str) -> str:
    """Validate that udid is a dedicated simulator UUID (never 'booted' or 'all')."""
    if type(udid) is not str:
        raise SessionError("INVALID_UDID", "Simulator UDID must be a dedicated UUID.", 2)
    cleaned = udid.strip()
    if cleaned.lower() in _DISALLOWED_UDIDS or not _UUID_RE.fullmatch(cleaned):
        raise SessionError("INVALID_UDID", "Simulator UDID must be a dedicated UUID.", 2)
    return cleaned.upper()


def _detect_media_format(header: bytes) -> Optional[str]:
    """Inspect magic bytes / container header and return 'png', 'jpeg', 'mp4', or 'mov'."""
    if len(header) >= 16 and header[:8] == b"\x89PNG\r\n\x1a\n" and header[12:16] == b"IHDR":
        return "png"
    if len(header) >= 4 and header[:3] == b"\xff\xd8\xff" and header[3] in (
        0xDB, 0xE0, 0xE1, 0xE2, 0xE3, 0xE8, 0xEC, 0xED, 0xEE, 0xFE, 0xC0, 0xC2,
    ):
        return "jpeg"
    if len(header) >= 12 and header[4:8] == b"ftyp":
        box_size = struct.unpack(">I", header[:4])[0]
        if box_size == 0 or box_size >= 12:
            major = header[8:12]
            if major in _MOV_BRANDS:
                return "mov"
            if major in _MP4_BRANDS:
                return "mp4"
            # Check compatible brands within the ftyp box header if present
            end = min(len(header), box_size) if box_size >= 16 else len(header)
            for offset in range(16, end - 3, 4):
                brand = header[offset:offset + 4]
                if brand in _MOV_BRANDS:
                    return "mov"
                if brand in _MP4_BRANDS:
                    return "mp4"
    return None


def generate_sample_png() -> bytes:
    """Generate a deterministic, reproducible 64x64 marker PNG using only stdlib."""
    width, height = 64, 64

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    rows = bytearray()
    for y in range(height):
        rows.append(0)  # filter type 0 (None)
        for x in range(width):
            if y < 12:
                # Top 4-color calibration bar
                band = x // 16
                if band == 0:
                    rgb = (230, 70, 64)
                elif band == 1:
                    rgb = (52, 184, 115)
                elif band == 2:
                    rgb = (52, 132, 230)
                else:
                    rgb = (242, 198, 52)
            elif 20 <= x < 44 and 20 <= y < 44:
                # Center white/dark checkerboard marker
                if ((x - 20) // 6 + (y - 20) // 6) % 2 == 0:
                    rgb = (245, 245, 245)
                else:
                    rgb = (24, 32, 48)
            else:
                rgb = (32, 42, 62)
            rows.extend(rgb)

    idat = zlib.compress(bytes(rows), level=9)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def movie_supported() -> bool:
    """Return True if the offline AVFoundation synthetic movie fixture is available."""
    return _MOVIE.is_file() or _MOVIE_SWIFT.is_file() and shutil.which("swiftc") is not None


def _generate_sample_movie(runner: Runner) -> bytes:
    """The checked-in marker is deterministic, with a source-only fallback."""
    if _MOVIE.is_file():
        if _MOVIE.is_symlink() or _MOVIE.stat().st_size > MAX_MEDIA_BYTES:
            raise SessionError("INVALID_FIXTURE", "Invalid bundled media fixture.", 4)
        data = _MOVIE.read_bytes()
        if hashlib.sha256(data).hexdigest() != _MOVIE_SHA256:
            raise SessionError("INVALID_FIXTURE", "Bundled movie did not match its digest.", 4)
        return data
    if not _MOVIE_SWIFT.is_file():
        raise SessionError("UNSUPPORTED_MEDIA", "Synthetic movie helper is unavailable.", 2)
    swiftc = shutil.which("swiftc")
    if not swiftc:
        raise SessionError("UNSUPPORTED_MEDIA", "swiftc is required for synthetic movie generation.", 2)

    with tempfile.TemporaryDirectory(prefix="apploop-gallery-movie-", dir="/tmp") as tmp_dir:
        os.chmod(tmp_dir, 0o700)
        tmp_path = Path(tmp_dir)
        exe_path = tmp_path / "make_movie"
        out_path = tmp_path / "sample.mp4"

        try:
            compile_res = runner(
                [
                    swiftc,
                    "-O",
                    str(_MOVIE_SWIFT),
                    "-o",
                    str(exe_path),
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError):
            raise SessionError("MOVIE_GENERATION_FAILED", "Failed to build synthetic movie helper.", 1)
        if compile_res.returncode != 0:
            raise SessionError("MOVIE_GENERATION_FAILED", "Failed to build synthetic movie helper.", 1)

        try:
            gen_res = runner(
                [str(exe_path), str(out_path)],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            raise SessionError("MOVIE_GENERATION_FAILED", "Failed to generate synthetic movie.", 1)
        if gen_res.returncode != 0 or not out_path.is_file():
            raise SessionError("MOVIE_GENERATION_FAILED", "Failed to generate synthetic movie.", 1)

        data = out_path.read_bytes()
        if not data or len(data) > MAX_MEDIA_BYTES:
            raise SessionError("MOVIE_GENERATION_FAILED", "Synthetic movie exceeded size limits.", 1)
        return data


def _validate_relative_asset(asset: str) -> Tuple[str, ...]:
    """Validate project-relative asset path inside apploop/media/ without traversal."""
    if type(asset) is not str or not asset or not asset.strip():
        raise SessionError("INVALID_ASSET", "Asset name must be a non-empty relative path.", 2)
    if "\x00" in asset or "\\" in asset or not all(ch.isprintable() for ch in asset):
        raise SessionError("INVALID_ASSET", "Asset name contains disallowed characters.", 2)
    if asset.startswith("/") or asset.startswith("~"):
        raise SessionError("INVALID_ASSET", "Asset path must be relative to apploop/media/.", 2)

    parts = asset.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise SessionError("INVALID_ASSET", "Asset path must not contain traversal segments.", 2)
    return tuple(parts)


def _check_no_symlink_dir(path: Path) -> None:
    try:
        meta = path.lstat()
    except FileNotFoundError:
        raise SessionError("ASSET_NOT_FOUND", "Media directory or asset does not exist.", 2)
    except OSError:
        raise SessionError("UNSAFE_ASSET", "Media path could not be inspected.", 3)
    if stat.S_ISLNK(meta.st_mode) or not stat.S_ISDIR(meta.st_mode):
        raise SessionError("UNSAFE_ASSET", "Media directory must not be a symlink.", 3)


def _read_project_asset(project: Path, asset: str) -> Tuple[str, bytes, str, str, str]:
    """Safely open, validate, and read a media file under <project>/apploop/media/."""
    parts = _validate_relative_asset(asset)
    normalized = "/".join(parts)

    ext = Path(parts[-1]).suffix.lower()
    if ext not in _EXT_TO_FORMAT:
        raise SessionError(
            "UNSUPPORTED_MEDIA",
            "Unsupported media format. Allowed formats: png, jpeg, mp4, mov.",
            2,
        )
    expected_fmt, mime, media_type = _EXT_TO_FORMAT[ext]

    apploop_dir = project / "apploop"
    media_dir = apploop_dir / "media"
    _check_no_symlink_dir(apploop_dir)
    _check_no_symlink_dir(media_dir)

    current = media_dir
    for segment in parts[:-1]:
        current = current / segment
        _check_no_symlink_dir(current)

    target = current / parts[-1]
    try:
        meta_lstat = target.lstat()
    except FileNotFoundError:
        raise SessionError("ASSET_NOT_FOUND", "Requested media asset does not exist.", 2)
    except OSError:
        raise SessionError("UNSAFE_ASSET", "Requested media asset could not be inspected.", 3)

    if stat.S_ISLNK(meta_lstat.st_mode):
        raise SessionError("UNSAFE_ASSET", "Symlinks are not allowed for media assets.", 3)

    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(target, flags)
    except FileNotFoundError:
        raise SessionError("ASSET_NOT_FOUND", "Requested media asset does not exist.", 2)
    except OSError:
        raise SessionError("UNSAFE_ASSET", "Media asset cannot be opened safely.", 3)

    try:
        meta = os.fstat(fd)
        if not stat.S_ISREG(meta.st_mode):
            raise SessionError("UNSAFE_ASSET", "Media asset must be a regular file.", 3)
        if meta.st_nlink != 1:
            raise SessionError("UNSAFE_ASSET", "Hardlinked media assets are not allowed.", 3)
        if meta.st_size <= 0:
            raise SessionError("INVALID_ASSET", "Media asset is empty.", 2)
        if meta.st_size > MAX_MEDIA_BYTES:
            raise SessionError("ASSET_TOO_LARGE", "Media asset exceeds the 30MB limit.", 2)

        with os.fdopen(fd, "rb") as stream:
            fd = -1  # ownership transferred to stream
            data = stream.read(MAX_MEDIA_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)

    if not data:
        raise SessionError("INVALID_ASSET", "Media asset is empty.", 2)
    if len(data) > MAX_MEDIA_BYTES:
        raise SessionError("ASSET_TOO_LARGE", "Media asset exceeds the 30MB limit.", 2)

    detected = _detect_media_format(data[:64])
    if detected != expected_fmt:
        raise SessionError(
            "UNSUPPORTED_MEDIA",
            "Media file header does not match its declared format.",
            2,
        )

    return normalized, data, expected_fmt, mime, media_type


def list_assets(project: Path) -> List[str]:
    """Return eligible relative asset names under apploop/media/, plus synthetic fixtures."""
    assets: List[str] = ["@sample"]
    if movie_supported():
        assets.append("@movie")

    project_path = Path(project)
    apploop_dir = project_path / "apploop"
    media_dir = apploop_dir / "media"

    for directory in (apploop_dir, media_dir):
        try:
            meta = directory.lstat()
        except OSError:
            return assets
        if stat.S_ISLNK(meta.st_mode) or not stat.S_ISDIR(meta.st_mode):
            return assets

    discovered: List[str] = []

    def _walk(current: Path, prefix: Tuple[str, ...]) -> None:
        try:
            entries = sorted(os.scandir(current), key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            try:
                meta = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISLNK(meta.st_mode):
                continue
            if stat.S_ISDIR(meta.st_mode):
                _walk(Path(entry.path), prefix + (entry.name,))
                continue
            if not stat.S_ISREG(meta.st_mode):
                continue
            if meta.st_nlink != 1 or meta.st_size <= 0 or meta.st_size > MAX_MEDIA_BYTES:
                continue
            ext = Path(entry.name).suffix.lower()
            if ext not in _EXT_TO_FORMAT:
                continue
            expected_fmt = _EXT_TO_FORMAT[ext][0]
            try:
                fd = os.open(entry.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except OSError:
                continue
            try:
                fmeta = os.fstat(fd)
                if (
                    not stat.S_ISREG(fmeta.st_mode)
                    or fmeta.st_nlink != 1
                    or fmeta.st_size <= 0
                    or fmeta.st_size > MAX_MEDIA_BYTES
                ):
                    continue
                header = os.read(fd, 64)
            except OSError:
                continue
            finally:
                os.close(fd)
            if _detect_media_format(header) == expected_fmt:
                discovered.append("/".join(prefix + (entry.name,)))

    _walk(media_dir, ())
    discovered.sort()
    assets.extend(discovered)
    return assets


def import_media(
    udid: str,
    project: Path,
    asset: str,
    *,
    runner: Optional[Runner] = None,
) -> Dict[str, object]:
    """Import an image or short movie into a dedicated iOS simulator's Photo Library."""
    normalized_udid = validate_udid(udid)
    run = runner or subprocess.run

    if type(asset) is not str or not asset.strip():
        raise SessionError("INVALID_ASSET", "Asset name must be a non-empty string.", 2)

    if asset == "@sample":
        data = generate_sample_png()
        normalized_asset = "@sample"
        fmt, mime, media_type = "png", "image/png", "image"
        ext = ".png"
        synthetic = True
    elif asset == "@movie":
        data = _generate_sample_movie(run)
        detected = _detect_media_format(data[:64])
        if detected not in ("mp4", "mov"):
            raise SessionError("MOVIE_GENERATION_FAILED", "Generated movie has invalid container header.", 1)
        normalized_asset = "@movie"
        fmt = detected
        mime = "video/mp4" if fmt == "mp4" else "video/quicktime"
        media_type = "video"
        ext = f".{fmt}"
        synthetic = True
    elif asset.startswith("@"):
        raise SessionError("INVALID_ASSET", "Unknown synthetic asset.", 2)
    else:
        normalized_asset, data, fmt, mime, media_type = _read_project_asset(Path(project), asset)
        ext = ".jpg" if fmt == "jpeg" else f".{fmt}"
        synthetic = False

    digest = hashlib.sha256(data).hexdigest()

    with tempfile.TemporaryDirectory(prefix="apploop-gallery-", dir="/tmp") as tmp_dir:
        os.chmod(tmp_dir, 0o700)
        staged = Path(tmp_dir) / f"media{ext}"
        fd = os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(data)
        finally:
            if fd >= 0:
                os.close(fd)

        try:
            result = run(
                ["xcrun", "simctl", "addmedia", normalized_udid, str(staged)],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError):
            raise SessionError(
                "SIMCTL_FAILED",
                "Failed to import media into simulator Photo Library.",
                1,
            )

        if result.returncode != 0:
            raise SessionError(
                "SIMCTL_FAILED",
                "Failed to import media into simulator Photo Library.",
                1,
            )

    return {
        "digest": digest,
        "type": media_type,
        "count": 1,
        "layer": LAYER_NAME,
        "asset": normalized_asset,
        "format": fmt,
        "mime": mime,
        "bytes": len(data),
        "synthetic": synthetic,
        "udid": normalized_udid,
        "uiSelected": False,
    }
