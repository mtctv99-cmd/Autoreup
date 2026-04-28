"""sever — Rewritten video processing server with clean architecture."""

import sys
from pathlib import Path

_DATA_DIR = Path(__file__).parent / "data"
sys.path.insert(0, str(_DATA_DIR))
