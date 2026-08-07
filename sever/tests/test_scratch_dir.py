from __future__ import annotations

import os
import time
from pathlib import Path

from sever.config import static


def test_get_scratch_dir_honors_env_override(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SEVER_SCRATCH_DIR", str(tmp_path / "scratch"))
    assert static.get_scratch_dir() == tmp_path / "scratch"


def test_get_scratch_dir_falls_back_when_nothing_usable(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("SEVER_SCRATCH_DIR", raising=False)
    monkeypatch.setattr(static, "_scratch_usable", lambda path: False)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    assert static.get_scratch_dir() == tmp_path / "sever_v2" / "tmp"


def test_ensure_scratch_dir_removes_only_stale_entries(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SEVER_SCRATCH_DIR", str(tmp_path))
    scratch = static.get_scratch_dir()

    stale = scratch / "stale-uuid"
    fresh = scratch / "fresh-uuid"
    stale.mkdir()
    fresh.mkdir()
    (stale / "leftover.wav").write_bytes(b"x")
    old = time.time() - static._STALE_SCRATCH_AGE_SECONDS - 60
    os.utime(stale, (old, old))

    assert static.ensure_scratch_dir() == scratch
    assert not stale.exists()
    assert fresh.exists()
