"""Filesystem locations shared by the whole app.

Runtime state (.env, commands.json, the SQLite databases, saved settings, MySQL pending files) lives in the
project root - the folder holding main.py and config.py - no matter which package the code that uses it is in.
"""

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
APP_DIR = PROJECT_ROOT / "app"
