"""Location of the files shipped with the package."""

from __future__ import annotations

import sys
from pathlib import Path


def package_dir() -> Path:
    """The `yuba` package directory; in a PyInstaller binary its files are unpacked to `sys._MEIPASS/yuba`."""
    bundle = getattr(sys, "_MEIPASS", None)
    if getattr(sys, "frozen", False) and bundle:
        return Path(bundle) / "yuba"
    return Path(__file__).resolve().parent
