"""Vietnamese TTS text normalization: digits/symbols must be spoken words."""

from __future__ import annotations

import re

import pytest

from sever.core.tts_text import normalize_vietnamese_tts_text


@pytest.mark.parametrize("raw, expected", [
    ("Tập 3 có 123 người", "Tập ba có một trăm hai mươi ba người"),
    ("14:30 chúng ta xuất phát", "mười bốn giờ ba mươi phút chúng ta xuất phát"),
    ("Đạt 50% sức mạnh", "Đạt năm mươi phần trăm sức mạnh"),
    ("Giá 5$", "Giá năm đô la"),
    ("$100", "một trăm đô la"),
    ("Nhận 100k", "Nhận một trăm nghìn"),
    ("Còn 1,5k pin", "Còn một nghìn năm trăm pin"),
    ("Cao 3,5 mét", "Cao ba phẩy năm mét"),
    ("Một 1/2 cái bánh", "Một một phần hai cái bánh"),
    ("Ba 3/4 phần", "Ba ba phần tư phần"),
    ("Tổng 1.000.000 đồng", "Tổng một triệu đồng"),
    ("Năm 2024", "Năm hai nghìn không trăm hai mươi tư"),
    ("21 người", "hai mươi mốt người"),
    ("15 người", "mười lăm người"),
    ("24 giờ", "hai mươi tư giờ"),
    ("iPhone 15 Pro", "iPhone mười lăm Pro"),
    ("a@b#c", "a b c"),
])
def test_normalizes_numbers_and_symbols(raw: str, expected: str) -> None:
    assert normalize_vietnamese_tts_text(raw) == expected


@pytest.mark.parametrize("raw", [
    "Tập 3 có 123 người",
    "14:30, 50%, $5, 100k",
    "1.000.000 và 3,5 và 1/2",
])
def test_no_digits_or_tts_glyphs_survive(raw: str) -> None:
    normalized = normalize_vietnamese_tts_text(raw)
    assert not re.search(r"\d", normalized)
    assert not re.search(r"[%$@#~^*_+=<>|{}\[\]]", normalized)


def test_empty_text_is_unchanged() -> None:
    assert normalize_vietnamese_tts_text("") == ""


def test_plain_vietnamese_is_unchanged() -> None:
    text = "Anh không thể bỏ mặc cô ấy như vậy."
    assert normalize_vietnamese_tts_text(text) == text
