"""`python -m yuba`, also the entry script of the standalone binary."""

import os
import sys

from yuba.cli import main

if __name__ == "__main__":
    if getattr(sys, "frozen", False) and sys.platform == "linux":
        # PyInstaller points this at its bundled libraries; git and tar must use the system's.
        original = os.environ.pop("LD_LIBRARY_PATH_ORIG", None)
        os.environ.pop("LD_LIBRARY_PATH", None)
        if original is not None:
            os.environ["LD_LIBRARY_PATH"] = original
    raise SystemExit(main())
