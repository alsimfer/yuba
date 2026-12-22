"""Tab icon files. The pages embed the same SVG and PNG as data URIs (`frontend/index.html`, `templates/hub.html`)."""

from __future__ import annotations

import struct

from yuba.paths import package_dir

FAVICON_SVG = package_dir() / "templates" / "favicon.svg"
FAVICON_PNG = package_dir() / "templates" / "favicon.png"  # favicon.svg rendered at 32x32


def _ico(png: bytes) -> bytes:
    """An ICO file holding one 32x32 PNG image."""
    header = struct.pack("<HHH", 0, 1, 1)
    entry = struct.pack("<BBBBHHII", 32, 32, 0, 0, 1, 32, len(png), len(header) + 16)
    return header + entry + png


def favicon(path: str) -> tuple[str, bytes] | None:
    """`(content type, body)` for a favicon URL path, else None."""
    if path == "/favicon.svg":
        return "image/svg+xml", FAVICON_SVG.read_bytes()
    if path == "/favicon.png":
        return "image/png", FAVICON_PNG.read_bytes()
    if path == "/favicon.ico":
        return "image/x-icon", _ico(FAVICON_PNG.read_bytes())
    return None
