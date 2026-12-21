"""Render a one-session link locally. Pairing via a copied URL remains available on failure."""

import base64
from pathlib import Path
import subprocess
from typing import Optional


def data_uri(url: str) -> Optional[str]:
    if not isinstance(url, str) or not url.isascii() or not 0 < len(url) <= 256:
        return None
    helper = Path(__file__).resolve().parents[1] / "providers" / "pencil-pad" / "PairingCode.swift"
    try:
        result = subprocess.run(
            ["/usr/bin/xcrun", "swift", str(helper)], input=url.encode("ascii"),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8, check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if len(result.stdout) > 256 * 1024 or not result.stdout.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    return "data:image/png;base64," + base64.b64encode(result.stdout).decode("ascii")
