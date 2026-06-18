"""Pytest bootstrap: put the project root on sys.path and isolate the test DB.

Flat module layout (no src/ package), so the root must be importable. We also
point DATABASE_PATH at a throwaway file before any module imports config, so
tests never touch the real data/predmarket.db.
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault(
    "DATABASE_PATH",
    str(Path(tempfile.gettempdir()) / "predmarket_test.db"),
)
