"""Package entrypoint bridging `meshcore-tele` CLI script to `src/main.py`."""

from __future__ import annotations

import sys
from pathlib import Path

# Ensure the parent `src/` directory is importable when invoked via the installed console script
_SRC_DIR = str(Path(__file__).resolve().parent.parent)
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from main import main  # noqa: E402

__all__ = ["main"]