"""Unit tests for upload idempotency helpers (no browser needed)."""
from __future__ import annotations

from sever.upload_queue.base_agent import dedup_key


def test_dedup_key_basic() -> None:
    assert dedup_key("  Trọng Sinh Năm 1972 Săn Rừng  ") == "trọng sinh năm 1972 săn rừng"


def test_dedup_key_first_line_only() -> None:
    assert dedup_key("Tập 8\n#hashtag #phim", 60) == "tập 8"


def test_dedup_key_collapses_whitespace() -> None:
    assert dedup_key("A   B\tC", 60) == "a b c"


def test_dedup_key_truncates() -> None:
    assert dedup_key("x" * 100, 60) == "x" * 60


def test_dedup_key_empty() -> None:
    assert dedup_key("", 60) == ""
    assert dedup_key("   \n  ", 60) == ""


def test_dedup_key_prefix_matches_truncated_wall_text() -> None:
    # Wall listings truncate captions — the key must fit inside what the wall shows.
    full = "Công Tử Ăn Chơi Hóa Trạng Nguyên - Tập 7 #phimhay #review #xuhuong #fyp #viral"
    wall_shown = "Công Tử Ăn Chơi Hóa Trạng Nguyên - Tập 7 #phimhay #review #xuhuong ..."
    key = dedup_key(full, 60)
    assert key and key in " ".join(wall_shown.split()).lower()


def test_dedup_key_distinguishes_same_prefix_episodes() -> None:
    # Series episodes share long prefixes — the key must still tell them apart
    # (a false dedup hit would SKIP a video, worse than a duplicate).
    a = dedup_key("Trọng Sinh Về Thập Niên 60 Cùng Cả Nhà Đổi Đời nhờ Không Gian", 60)
    b = dedup_key("Trọng Sinh Về Thập Niên 60: Mang Theo Không Gian Giúp Gia Đình", 60)
    assert a != b
