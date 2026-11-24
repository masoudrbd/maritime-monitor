#!/usr/bin/env python3
"""Convenience entry point for Maritime Environmental Monitor."""

from __future__ import annotations

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from maritime_monitor.pipeline import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
