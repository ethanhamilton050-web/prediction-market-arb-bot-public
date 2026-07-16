"""Pytest bootstrap: isolate the test DB.

Point DATABASE_PATH at a throwaway file before any module imports config, so tests
never touch the real data/predmarket.db. The project root is put on sys.path by the
`pythonpath = ["."]` setting in pyproject.toml (pytest's native flat-layout support).
"""
import os
import tempfile
from pathlib import Path

# Force, NOT setdefault: a DATABASE_PATH already exported for the live bot must never leak
# the real ledger into tests. setdefault honored an ambient real path, so a `pytest` run with
# DATABASE_PATH set once wrote stray F1/K1 fixture positions into data/predmarket.db — whose
# duplicate dedup key then blocked init_db's UNIQUE index (R52). Tests always use a throwaway.
os.environ["DATABASE_PATH"] = str(Path(tempfile.gettempdir()) / "predmarket_test.db")
