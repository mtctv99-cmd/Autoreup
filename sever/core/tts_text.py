"""Deterministic Vietnamese text prep for TTS.

The translation prompt asks the model to spell numbers/symbols out, but an LLM
can still return digits. The remote TTS voice then reads a bare digit stream or
symbol glyphs incorrectly (e.g. "1.000" -> "một chấm không không không"),
so keep a deterministic backstop at the synthesis boundary.

Only Vietnamese speech text passes through here; subtitles keep the original
translated form (digits are fine on screen).
"""

from __future__ import annotations

import re

_DIGITS = ("không", "một", "hai", "ba", "bốn", "năm", "sáu", "bảy", "tám", "chín")
_SCALES = ("", "nghìn", "triệu", "tỷ", "nghìn tỷ", "triệu tỷ")

_TIME_COLON = re.compile(r"\b(\d{1,2})\s*[:hg]\s*(\d{2})\b")
_TIME_HOUR = re.compile(r"\b(\d{1,2})\s*h\b")
_PERCENT = re.compile(r"(\d+(?:[.,]\d+)?)\s*%")
_USD_LEFT = re.compile(r"\$\s*(\d+(?:[.,]\d+)?)")
_USD_RIGHT = re.compile(r"(\d+(?:[.,]\d+)?)\s*\$")
_K_SUFFIX = re.compile(r"\b(\d+(?:[.,]\d+)?)\s*(k|K)\b")
_TR_SUFFIX = re.compile(r"\b(\d+(?:[.,]\d+)?)\s*(tr|triệu)\b")
_THOUSANDS = re.compile(r"\b\d{1,3}(?:[.,]\d{3})+\b")
_FRACTION = re.compile(r"\b(\d+)\s*/\s*(\d+)\b")
_DECIMAL = re.compile(r"\b(\d+)[.,](\d+)\b")
_INTEGER = re.compile(r"\b\d+\b")
_JUNK = re.compile(r"[~@#$%^&*_+=<>|\\{}\[\]]")


def _read_three(value: int, *, pad: bool) -> str:
    """Read 0..999; pad keeps the hundreds place when a higher group exists."""
    hundreds, rest = divmod(value, 100)
    tens, units = divmod(rest, 10)
    parts: list[str] = []
    if hundreds or pad:
        parts.append(f"{_DIGITS[hundreds]} trăm")
    if tens == 0:
        if units and (hundreds or pad):
            parts.append("lẻ")
    elif tens == 1:
        parts.append("mười")
    else:
        parts.append(f"{_DIGITS[tens]} mươi")
    if units:
        if units == 1 and tens > 1:
            parts.append("mốt")
        elif units == 5 and tens >= 1:
            parts.append("lăm")
        elif units == 4 and tens >= 2:
            parts.append("tư")
        else:
            parts.append(_DIGITS[units])
    return " ".join(parts)


def _read_integer(value: int) -> str:
    if value == 0:
        return _DIGITS[0]
    groups: list[tuple[int, int]] = []
    index = 0
    remaining = value
    while remaining > 0:
        remaining, group = divmod(remaining, 1000)
        if group:
            groups.append((index, group))
        index += 1
    highest = max(position for position, _ in groups)
    by_position = dict(groups)
    parts: list[str] = []
    for position in range(highest, -1, -1):
        group = by_position.get(position)
        if group is None:
            continue
        parts.append(_read_three(group, pad=group < 100 and position < highest))
        if _SCALES[position]:
            parts.append(_SCALES[position])
    return " ".join(parts)


def _parse_number(raw: str) -> int | None:
    cleaned = raw.replace(".", "").replace(",", "")
    try:
        return int(cleaned)
    except ValueError:
        return None


def _read_decimal(match: re.Match[str]) -> str:
    whole = _parse_number(match.group(1))
    fraction = match.group(2)
    if whole is None:
        return match.group(0)
    if fraction.startswith("0"):
        spoken_fraction = " ".join(_DIGITS[int(d)] for d in fraction)
    else:
        spoken_fraction = _read_integer(int(fraction))
    return f"{_read_integer(whole)} phẩy {spoken_fraction}"


def _read_fraction(match: re.Match[str]) -> str:
    numerator = _parse_number(match.group(1))
    denominator = _parse_number(match.group(2))
    if numerator is None or denominator is None:
        return match.group(0)
    spoken_denominator = "tư" if denominator == 4 else _read_integer(denominator)
    return f"{_read_integer(numerator)} phần {spoken_denominator}"


def _read_scaled(match: re.Match[str], multiplier: int) -> str:
    raw = match.group(1)
    decimal = re.fullmatch(r"(\d+)[.,](\d+)", raw)
    if decimal:
        whole = int(decimal.group(1))
        fraction = decimal.group(2)
        fraction_value = int(fraction) * multiplier // (10 ** len(fraction))
        return _read_integer(whole * multiplier + fraction_value)
    return _read_integer(int(raw) * multiplier)


def _read_thousands(match: re.Match[str]) -> str:
    value = _parse_number(match.group(0))
    return _read_integer(value) if value is not None else match.group(0)


def _read_integer_match(match: re.Match[str]) -> str:
    return _read_integer(int(match.group(0)))


def normalize_vietnamese_tts_text(text: str) -> str:
    """Spell out digits/symbols and drop glyphs a Vietnamese TTS voice mangles."""
    if not text:
        return text
    result = text
    result = _TIME_COLON.sub(
        lambda m: f"{_read_integer(int(m.group(1)))} giờ {_read_integer(int(m.group(2)))} phút",
        result,
    )
    result = _TIME_HOUR.sub(lambda m: f"{_read_integer(int(m.group(1)))} giờ", result)
    result = _PERCENT.sub(
        lambda m: f"{_read_number_token(m.group(1))} phần trăm",
        result,
    )
    result = _USD_LEFT.sub(lambda m: f"{_read_number_token(m.group(1))} đô la", result)
    result = _USD_RIGHT.sub(lambda m: f"{_read_number_token(m.group(1))} đô la", result)
    result = _K_SUFFIX.sub(lambda m: _read_scaled(m, 1000), result)
    result = _TR_SUFFIX.sub(lambda m: _read_scaled(m, 1_000_000), result)
    result = _THOUSANDS.sub(_read_thousands, result)
    result = _FRACTION.sub(_read_fraction, result)
    result = _DECIMAL.sub(_read_decimal, result)
    result = _INTEGER.sub(_read_integer_match, result)
    result = _JUNK.sub(" ", result)
    result = re.sub(r"\s+", " ", result).strip()
    return result


def _read_number_token(raw: str) -> str:
    """Read a decimal-or-integer token used inside percent/currency phrases."""
    decimal = re.fullmatch(r"(\d+)[.,](\d+)", raw)
    if decimal:
        return _read_decimal(decimal)
    return _read_integer(int(raw))
